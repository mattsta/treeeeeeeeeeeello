"""What the store takes up on disk, and how to make it smaller without losing anything.

- `size` measures every table and index, and everything beside the store.
- `compact` rewrites recorded model bodies (`model_calls`) as zlib-compressed BLOBs.
  Each one is decompressed and compared with the original before it is written, and
  the table's update trigger compares them again inside the write (plugins/schema.sql).
- `vacuum` gives the space compaction freed inside the file back to the disk.

Used by `storage …`, /storage and the operations registry.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import procs, resources
from .config import AppConfig
from .store import (
    MIN_PACK_BYTES,
    Store,
    SyncBusy,
    compress_body,
    connect,
    ensure_schema,
)

if TYPE_CHECKING:
    from .operations import Operation, OperationContext

BATCH_BYTES = 4_000_000  # body bytes per write transaction: each holds the lock briefly
SAMPLE = 40  # calls compressed to estimate a dry run
SPARE = 1.1  # free space asked for before a vacuum, relative to what it writes

BODIES = ("request_body", "response_body")
# A body `compact` would compress. octet_length and typeof read only the row header.
_LONG_TEXT = f"typeof({{c}}) = 'text' AND octet_length({{c}}) >= {MIN_PACK_BYTES}"

Progress = Callable[..., None]


class StorageError(RuntimeError):
    pass


def _bytes_where(test: str) -> str:
    """SQL: the stored bytes of a call's bodies that pass `test`."""
    return " + ".join(f"iif({test.format(c=c)}, octet_length({c}), 0)" for c in BODIES)


def _quiet(message: str, done: int | None = None, total: int | None = None) -> None:
    pass


def human(n: float) -> str:
    """Decimal units, as the web pages show sizes."""
    for unit in ("bytes", "kB", "MB", "GB"):
        if abs(n) < 1000:
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


# --- size ------------------------------------------------------------------------


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def has_dbstat(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1 FROM dbstat LIMIT 1").fetchone()
        return True
    except sqlite3.OperationalError:
        return False


def _estimate(conn: sqlite3.Connection, columns: list[str], table: str) -> int:
    """Bytes of the values themselves plus a few per value and row, without page overhead."""
    lengths = " + ".join(f"coalesce(octet_length({_quote(c)}), 0)" for c in columns)
    return conn.execute(
        f"SELECT coalesce(sum({lengths} + {len(columns) + 8}), 0) FROM {_quote(table)}"
    ).fetchone()[0]


def tables(
    conn: sqlite3.Connection, progress: Progress = _quiet, measured: bool | None = None
) -> list[dict[str, Any]]:
    """Rows and bytes of every table and index, biggest first. Measured page by page
    (dbstat) when this SQLite can, else estimated from the lengths of the values."""
    measured = has_dbstat(conn) if measured is None else measured
    objects = conn.execute(
        "SELECT type, name, tbl_name FROM sqlite_master WHERE rootpage > 0"
        " UNION ALL SELECT 'table', 'sqlite_schema', 'sqlite_schema' ORDER BY 3, 1 DESC"
    ).fetchall()
    counts: dict[str, int] = {}
    found = []
    for i, (kind, name, table) in enumerate(objects):
        if table not in counts:
            progress(f"measuring {table}", i, len(objects))
            counts[table] = conn.execute(
                f"SELECT count(*) FROM {_quote(table)}"
            ).fetchone()[0]
        if measured:
            size = conn.execute(
                "SELECT sum(pgsize) FROM dbstat WHERE name = ? AND aggregate = TRUE",
                (name,),
            ).fetchone()[0]
        else:
            pragma = "table_info" if kind == "table" else "index_info"
            column = 1 if kind == "table" else 2
            columns = [
                r[column] for r in conn.execute(f"PRAGMA {pragma}({_quote(name)})")
            ]
            size = _estimate(conn, [c for c in columns if c], table)
        found.append(
            {
                "name": name,
                "type": kind,
                "table": table,
                "rows": counts[table],
                "bytes": size or 0,
            }
        )
    return sorted(found, key=lambda o: -o["bytes"])


def pages(conn: sqlite3.Connection) -> dict[str, int]:
    count, free, size = (
        conn.execute(f"PRAGMA {p}").fetchone()[0]
        for p in ("page_count", "freelist_count", "page_size")
    )
    return {
        "page_size": size,
        "pages": count,
        "free_pages": free,
        "free_bytes": free * size,
        "live_bytes": (count - free) * size,
    }


def bodies(conn: sqlite3.Connection) -> dict[str, int]:
    """Recorded model bodies, compressed and not (short ones, which stay text, are not
    counted). Reads row headers only, so it is quick however large the bodies are."""
    sums = {}
    for key, test in (
        ("uncompressed", _LONG_TEXT),
        ("compressed", "typeof({c}) = 'blob'"),
    ):
        sums[key] = " + ".join(f"({test.format(c=c)})" for c in BODIES)
        sums[f"{key}_bytes"] = _bytes_where(test)
    columns = ", ".join(f"coalesce(sum({v}), 0) AS {k}" for k, v in sums.items())
    return dict(
        conn.execute(f"SELECT count(*) AS calls, {columns} FROM model_calls").fetchone()
    )


def files_under(path: Path) -> Iterator[Path]:
    for folder, _, names in os.walk(path):
        yield from (Path(folder) / name for name in names)


def _bytes_of(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:  # deleted meanwhile, or a dangling link
        return 0


def beside_the_store(config: AppConfig) -> list[dict[str, Any]]:
    """Everything else in the data dir (attachments, backups, logs, …), biggest first."""
    store_files = {f"{config.db_path.name}{s}" for s in ("", "-wal", "-shm")}
    found = []
    for entry in config.data_dir.iterdir():
        if entry.name in store_files:
            continue
        contents = list(files_under(entry)) if entry.is_dir() else [entry]
        found.append(
            {
                "name": entry.name + ("/" if entry.is_dir() else ""),
                "files": len(contents),
                "bytes": sum(map(_bytes_of, contents)),
            }
        )
    return sorted(found, key=lambda e: -e["bytes"])


def missing_shards(gguf: Path) -> list[str]:
    """Names of a model's files that are absent or empty (a split GGUF has several)."""
    return [f.name for f in resources.gguf_files(gguf) if not _bytes_of(f)]


def model_files(config: AppConfig) -> list[dict[str, Any]]:
    """The model files the config names, wherever they are."""
    from .embedding.profiles import from_config

    models = {p.name: p.gguf for p in from_config(config)[1].values()}
    if config.models and config.models.server:
        models[config.models.chat_model or "chat model"] = config.models.server.gguf
    found = []
    for name, gguf in models.items():
        shards = resources.gguf_files(gguf)
        found.append(
            {
                "name": name,
                "file": gguf.name,
                "files": len(shards),
                "bytes": sum(map(_bytes_of, shards)),
                "missing": missing_shards(gguf),
                "in_data_dir": gguf.resolve().is_relative_to(config.data_dir.resolve()),
            }
        )
    return found


def size(
    config: AppConfig, progress: Progress = _quiet, measured: bool | None = None
) -> dict[str, Any]:
    """Bytes and rows per table and index, and every other file of the installation."""
    db = config.db_path
    conn = connect(db, check_same_thread=False, read_only=True)
    try:
        if measured is None:
            measured = has_dbstat(conn)
        objects = tables(conn, progress, measured)
        store = {
            "file_bytes": _bytes_of(db),
            "wal_bytes": _bytes_of(Path(f"{db}-wal")),
            **pages(conn),
        }
        packed = bodies(conn)
    finally:
        conn.close()
    progress("adding up files")
    beside = beside_the_store(config)
    models = model_files(config)
    outside = sum(m["bytes"] for m in models if not m["in_data_dir"])
    total = (
        store["file_bytes"]
        + store["wal_bytes"]
        + sum(e["bytes"] for e in beside)
        + outside
    )
    return {
        "method": "measured page by page (dbstat)"
        if measured
        else "estimated from the lengths of the stored values (this SQLite has no dbstat)",
        "store": store,
        "bodies": packed,
        "tables": objects,
        "files": beside,
        "models": models,
        "total_bytes": total,
    }


# --- compaction ------------------------------------------------------------------


def _pending(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """(call id, body bytes to compress) of every call with a long body stored as text."""
    return [
        (r[0], r[1])
        for r in conn.execute(
            f"SELECT id, {_bytes_where(_LONG_TEXT)} AS n FROM model_calls WHERE n > 0 ORDER BY id"
        )
    ]


def _packed(conn: sqlite3.Connection, call_id: int) -> list[tuple[bytes, int] | None]:
    """[request, response] of one call as (compressed, original size), None where the
    body stays as it is. Raises unless decompressing gives back the exact bytes."""
    row = conn.execute(
        "SELECT "
        + ", ".join(
            f"iif({_LONG_TEXT.format(c=c)}, CAST({c} AS BLOB), NULL)" for c in BODIES
        )
        + " FROM model_calls WHERE id = ?",
        (call_id,),
    ).fetchone()
    out: list[tuple[bytes, int] | None] = []
    for raw in row:
        if raw is None:
            out.append(None)
            continue
        packed = compress_body(raw)
        if zlib.decompress(packed) != raw or raw.decode().encode() != raw:
            raise StorageError(
                f"model call {call_id}: a body does not survive compression; nothing was changed"
            )
        out.append((packed, len(raw)))
    return out


def estimate(db_path: Path, sample: int = SAMPLE) -> dict[str, Any]:
    """What `compact` would do, from compressing an evenly spread sample of calls."""
    conn = connect(db_path, check_same_thread=False, read_only=True)
    try:
        pending = _pending(conn)
        before = sum(n for _, n in pending)
        step = max(1, len(pending) // sample)
        chosen = pending[step // 2 :: step][:sample]
        started = time.perf_counter()
        original = packed = 0
        for call_id, _ in chosen:
            for body in _packed(conn, call_id):
                if body:
                    packed += len(body[0])
                    original += body[1]
        seconds = time.perf_counter() - started
    finally:
        conn.close()
    ratio = packed / original if original else 1.0
    return {
        "calls": len(pending),
        "before_bytes": before,
        "estimated_after_bytes": round(before * ratio),
        "estimated_saved_bytes": round(before * (1 - ratio)),
        "sampled_calls": len(chosen),
        "sampled_bytes": original,
        "sample_seconds": round(seconds, 3),
    }


def _batches(pending: list[tuple[int, int]]) -> Iterator[tuple[list[int], int]]:
    ids: list[int] = []
    held = 0
    for call_id, n in pending:
        ids.append(call_id)
        held += n
        if held >= BATCH_BYTES:
            yield ids, held
            ids, held = [], 0
    if ids:
        yield ids, held


def compact(db_path: Path, progress: Progress = _quiet) -> dict[str, Any]:
    """Compress every long recorded body in place. Safe beside a running server: the
    work happens outside the write lock, which each small batch takes only to store
    its result. Interrupted, it keeps what is done; the next run does the rest."""
    ensure_schema(db_path)
    conn = connect(db_path, check_same_thread=False)
    try:
        trigger = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'model_calls_no_update'"
        ).fetchone()
        if trigger is None or "body_text(" not in trigger[0]:
            raise StorageError(
                "the trigger that keeps model_calls append-only is missing; start the "
                "server once without --read-only (it recreates it), then try again"
            )
        pending = _pending(conn)
        total = sum(n for _, n in pending)
        read = written = 0
        progress(f"{len(pending)} calls to compress, {human(total)}", 0, total)
        for ids, held in _batches(pending):
            changes = []
            for call_id in ids:
                request, response = _packed(conn, call_id)
                changes.append(
                    (*(request or (None, None)), *(response or (None, None)), call_id)
                )
                written += sum(len(b[0]) for b in (request, response) if b)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "UPDATE model_calls SET request_body = coalesce(?, request_body),"
                    " request_bytes = coalesce(?, request_bytes),"
                    " response_body = coalesce(?, response_body),"
                    " response_bytes = coalesce(?, response_bytes) WHERE id = ?",
                    changes,
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            read += held
            progress(
                f"compressed {human(read)} of {human(total)}, saved {human(read - written)}",
                read,
                total,
            )
        free = pages(conn)["free_bytes"]
    finally:
        conn.close()
    return {
        "calls": len(pending),
        "before_bytes": total,
        "after_bytes": written,
        "saved_bytes": total - written,
        "reclaimable_bytes": free,
    }


# --- vacuum ----------------------------------------------------------------------


def _temp_dir() -> Path:
    """Where SQLite puts the copy VACUUM builds."""
    return Path(os.environ.get("SQLITE_TMPDIR") or tempfile.gettempdir())


def vacuum_plan(config: AppConfig) -> dict[str, Any]:
    """What a vacuum would give back, and every reason not to run it now. It writes the
    live data twice: to a temporary file, then through the write-ahead log."""
    conn = connect(config.db_path, check_same_thread=False, read_only=True)
    try:
        now = pages(conn)
    finally:
        conn.close()
    data_dir = config.data_dir.resolve()
    need: dict[int, tuple[Path, int]] = {}
    for place in (data_dir, _temp_dir()):
        device = place.stat().st_dev
        first, bytes_ = need.get(device, (place, 0))
        need[device] = first, bytes_ + int(now["live_bytes"] * SPARE)
    blockers = [
        f"{p.name} (pid {p.pid}) is serving this store; stop it with "
        f"`treeeeeeeeeeeello procs stop {p.name}`"
        for p in procs.all_procs(kind="web")
        if p.data_dir is None or Path(p.data_dir) == data_dir
    ]
    for place, bytes_ in need.values():
        free = shutil.disk_usage(place).free
        if free < bytes_:
            blockers.append(
                f"it needs {human(bytes_)} free under {place}, and {human(free)} is"
            )
    return {
        "file_bytes": _bytes_of(config.db_path),
        "reclaimable_bytes": now["free_bytes"],
        "needed_bytes": sum(b for _, b in need.values()),
        "blockers": blockers,
    }


def vacuum(config: AppConfig, progress: Progress = _quiet) -> dict[str, Any]:
    """Rebuild the store file without its free pages. Refused while a registered web
    server or a sync uses the store, or without room for the copies it makes."""
    plan = vacuum_plan(config)
    if plan["blockers"]:
        raise StorageError("not vacuumed: " + "; ".join(plan["blockers"]))
    with Store(config.db_path) as store:
        try:
            with store.sync_lock():
                progress(f"rewriting {human(plan['file_bytes'])}")
                store.conn.execute("VACUUM")
                progress("folding the write-ahead log into the store")
                busy = store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[
                    0
                ]
        except SyncBusy as exc:
            raise StorageError(f"not vacuumed: {exc}") from exc
        except sqlite3.OperationalError as exc:
            raise StorageError(
                f"not vacuumed: {exc}; something else is using the store"
            ) from exc
    after = _bytes_of(config.db_path)
    return {
        "before_bytes": plan["file_bytes"],
        "after_bytes": after,
        "saved_bytes": plan["file_bytes"] - after,
        "checkpointed": not busy,
    }


# --- operator actions ------------------------------------------------------------


def readable(result: dict[str, Any]) -> dict[str, Any]:
    """`before_bytes: 1200000` → `before: 1.2 MB`, for people."""
    return {
        k.removesuffix("_bytes").replace("_", " "): human(v)
        if k.endswith("_bytes")
        else v
        for k, v in result.items()
    }


def operations(ctx: OperationContext) -> list[Operation]:
    from .operations import Operation

    def measure(ctx: OperationContext, progress: Progress) -> dict[str, Any]:
        found = size(ctx.config, progress)
        summary = {
            "total": human(found["total_bytes"]),
            "store": human(found["store"]["file_bytes"]),
            "free inside the store": human(found["store"]["free_bytes"]),
            **{o["name"]: human(o["bytes"]) for o in found["tables"][:5]},
            **{e["name"]: human(e["bytes"]) for e in found["files"][:5]},
        }
        progress(", ".join(f"{k} {v}" for k, v in summary.items()))
        return summary

    def compress(ctx: OperationContext, progress: Progress) -> dict[str, Any]:
        return readable(compact(ctx.config.db_path, progress))

    return [
        Operation(
            "storage-size",
            "measure the store",
            "Bytes per table, index and folder (details: `storage size`, /storage)",
            measure,
            label="Measure size",
        ),
        Operation(
            "storage-compact",
            "compress recorded model calls",
            "Store recorded model requests and responses compressed; nothing is lost",
            compress,
            confirm="Compress every recorded model request and response? Each is checked "
            "to decompress to the exact original before it is replaced.",
            label="Compress model calls",
        ),
    ]
