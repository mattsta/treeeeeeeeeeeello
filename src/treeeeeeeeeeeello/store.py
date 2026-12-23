"""SQLite store: the append-only ledger plus derived current-state tables."""

from __future__ import annotations

import fcntl
import hashlib
import json
import shutil
import sqlite3
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any, Self

from . import normalize
from .client import CallRecord

# Bump whenever schema.sql changes. Stores are upgraded by re-applying the
# idempotent schema (CREATE ... IF NOT EXISTS) when their recorded version differs.
#   1: initial      2: attachment_errors      3: plugin + synthetic tables
#   4: model_calls, model_call_cards, embeddings, classifications
#   5–6: embeddings cache reshaped (profile, template, purpose, prefix, vector): see MIGRATIONS
#   7: retrieval eval tables (eval_queries, eval_judgments, eval_runs, eval_results)
#   10: synthetic_pins
#   11: model_calls bodies may be compressed: request_bytes, response_bytes, and an
#       update trigger that allows nothing but a change of encoding
SCHEMA_VERSION = "11"


def _add_body_sizes(conn: sqlite3.Connection) -> None:
    """v11: room for the original size of a compressed body. The old update trigger
    goes; schema.sql, applied right after this, creates its successor."""
    conn.execute("BEGIN IMMEDIATE")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(model_calls)")}
    for column in ("request_bytes", "response_bytes"):
        if columns and column not in columns:
            conn.execute(f"ALTER TABLE model_calls ADD COLUMN {column} INTEGER")
    conn.execute("DROP TRIGGER IF EXISTS model_calls_no_update")
    conn.commit()


# Reshaping steps (SQL, or a function) keyed by the version that introduces them.
# Only caches may be dropped here; ledger and ground-truth tables are never rewritten.
MIGRATIONS: dict[int, str | Callable[[sqlite3.Connection], None]] = {
    # embeddings is a cache (every vector is reproducible, and the calls that made
    # them stay in model_calls); its layout changed, so rebuild it empty.
    6: "DROP TABLE IF EXISTS embeddings;",
    11: _add_body_sizes,
}


class SchemaOutdated(RuntimeError):
    pass


def recorded_schema_version(db_path: Path) -> str | None:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def ensure_schema(db_path: Path, allow_upgrade: bool = True) -> str | None:
    """Bring an existing store's schema up to date. Returns the old version if
    an upgrade happened, None if already current. With allow_upgrade=False an
    outdated store raises SchemaOutdated instead of being written to."""
    current = recorded_schema_version(db_path)
    if current == SCHEMA_VERSION:
        return None
    if not allow_upgrade:
        raise SchemaOutdated(
            f"store schema is v{current}, this version needs v{SCHEMA_VERSION}; "
            "run `treeeeeeeeeeeello status` once (it upgrades the schema) before serving read-only"
        )
    Store(db_path).close()
    return current or "none"


# Object kinds that belong to a board and are fully re-listed on every board
# fetch, so their absence in a fetch means Trello deleted them.
BOARD_SCOPED_KINDS = ("list", "card", "label", "checklist", "custom_field")


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def content_hash(raw: dict[str, Any]) -> str:
    canonical = json.dumps(
        normalize.hashable(raw), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


# --- recorded model bodies --------------------------------------------------------
# A model_calls body is TEXT, or a BLOB holding the zlib-compressed UTF-8 text.

MIN_PACK_BYTES = 512  # shorter bodies stay text: compressing them gains nothing


def compress_body(raw: bytes) -> bytes:
    return zlib.compress(raw, 6)


def pack_body(text: str | None) -> str | bytes | None:
    """How a body is stored: compressed, unless it is short."""
    raw = (text or "").encode()
    return text if len(raw) < MIN_PACK_BYTES else compress_body(raw)


def body_text(value: str | bytes | None) -> str | None:
    """A recorded request or response body as text, whichever way it is stored. Also
    an SQL function on every connection the app opens: `body_text(response_body)`."""
    return zlib.decompress(value).decode() if isinstance(value, bytes) else value


def register_functions(conn: sqlite3.Connection) -> None:
    conn.create_function("body_text", 1, body_text, deterministic=True)


class SyncBusy(RuntimeError):
    pass


@dataclass
class RecordResult:
    changed: bool
    seq: int | None = None


def connect(
    path: Path, check_same_thread: bool = True, read_only: bool = False
) -> sqlite3.Connection:
    """A connection tuned for one writer (sync) alongside readers/local edits.
    read_only=True opens with SQLite's mode=ro: every write raises."""
    target = f"file:{path}?mode=ro" if read_only else str(path)
    conn = sqlite3.connect(
        target, timeout=30, check_same_thread=check_same_thread, uri=read_only
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    register_functions(conn)
    return conn


class Store:
    def __init__(self, path: Path, init_schema: bool = True):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = connect(path)
        if init_schema:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self._migrate()
            for schema in (
                resources.files(__package__) / "schema.sql",
                resources.files(__package__) / "plugins" / "schema.sql",
            ):
                self.conn.executescript(schema.read_text())
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION,),
            )
            self.conn.commit()

    def _migrate(self) -> None:
        """Run MIGRATIONS for versions newer than the store's, before the
        idempotent schema is (re)applied. Only for changes CREATE ... IF NOT
        EXISTS can't express (reshaping an existing table)."""
        try:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.OperationalError:
            return  # brand-new store: the schema creates everything
        current = int(row[0]) if row else 0
        for version in sorted(MIGRATIONS):
            if current < version:
                step = MIGRATIONS[version]
                if isinstance(step, str):
                    self.conn.executescript(step)
                else:
                    step(self.conn)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    # --- sync runs ---------------------------------------------------------------

    @contextmanager
    def sync_lock(self) -> Iterator[None]:
        """Exclusive per-store sync lock (an OS file lock, released if the process
        dies). Holding it proves no other sync is live, so any run still marked
        'running' was interrupted and is closed out as failed."""
        lock_path = self.path.parent / "sync.lock"
        with lock_path.open("w") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SyncBusy(f"another sync is running against {self.path}") from None
            try:
                with self.transaction() as conn:
                    conn.execute(
                        "UPDATE sync_runs SET status = 'failed', finished_at = ?,"
                        " error = 'interrupted: the process ended before this run finished'"
                        " WHERE status = 'running'",
                        (utcnow(),),
                    )
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def start_run(self, workspace: str, mode: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs (workspace, mode, started_at) VALUES (?, ?, ?)",
                (workspace, mode, utcnow()),
            )
        return int(cur.lastrowid or 0)

    def finish_run(
        self, run_id: int, status: str, error: str | None = None, **counters: float
    ) -> None:
        sets = ", ".join(f"{k} = ?" for k in counters)
        with self.transaction() as conn:
            conn.execute(
                f"UPDATE sync_runs SET finished_at = ?, status = ?, error = ?"
                f"{', ' + sets if sets else ''} WHERE id = ?",
                (utcnow(), status, error, *counters.values(), run_id),
            )

    def log_call(self, run_id: int | None, call: CallRecord) -> None:
        self.conn.execute(
            "INSERT INTO api_calls (sync_run_id, at, method, path, params, status, attempt,"
            " duration_ms, response_bytes, token_remaining, key_remaining)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                utcnow(),
                call.method,
                call.path,
                json.dumps(call.params, sort_keys=True),
                call.status,
                call.attempt,
                round(call.duration_ms, 1),
                call.response_bytes,
                call.rate_limit.get("token_remaining"),
                call.rate_limit.get("key_remaining"),
            ),
        )
        self.conn.commit()

    # --- versioned objects -----------------------------------------------------

    def record(
        self,
        kind: str,
        raw: dict[str, Any],
        run_id: int,
        board_id: str | None,
        deleted: bool = False,
    ) -> RecordResult:
        """Append a version if the object changed, and project it into current state."""
        digest = content_hash(raw)
        head = self.conn.execute(
            "SELECT content_hash, deleted FROM object_heads WHERE kind = ? AND id = ?",
            (kind, raw["id"]),
        ).fetchone()
        if head and head["content_hash"] == digest and bool(head["deleted"]) == deleted:
            return RecordResult(changed=False)

        cur = self.conn.execute(
            "INSERT INTO object_versions"
            " (kind, id, board_id, sync_run_id, observed_at, deleted, content_hash, raw)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                raw["id"],
                board_id,
                run_id,
                utcnow(),
                int(deleted),
                digest,
                json.dumps(raw, sort_keys=True),
            ),
        )
        seq = cur.lastrowid
        self.conn.execute(
            "INSERT INTO object_heads (kind, id, board_id, seq, content_hash, deleted)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(kind, id) DO UPDATE SET board_id = excluded.board_id,"
            " seq = excluded.seq, content_hash = excluded.content_hash, deleted = excluded.deleted",
            (kind, raw["id"], board_id, seq, digest, int(deleted)),
        )
        normalize.apply(kind, self.conn, raw, deleted)
        return RecordResult(changed=True, seq=seq)

    def tombstone_missing(
        self, board_id: str, kind: str, seen: Iterable[str], run_id: int
    ) -> int:
        """Mark objects of `kind` on this board that a full fetch didn't return as deleted."""
        seen_ids = set(seen)
        rows = self.conn.execute(
            "SELECT h.id, v.raw FROM object_heads h JOIN object_versions v ON v.seq = h.seq"
            " WHERE h.kind = ? AND h.board_id = ? AND h.deleted = 0",
            (kind, board_id),
        ).fetchall()
        count = 0
        for row in rows:
            if row["id"] not in seen_ids:
                self.record(
                    kind, json.loads(row["raw"]), run_id, board_id, deleted=True
                )
                count += 1
        return count

    def rebuild(self) -> int:
        """Regenerate every current-state table from the ledger's latest versions,
        and recompute head hashes so changes to hashing rules take effect."""
        with self.transaction() as conn:
            for table in normalize.CURRENT_STATE_TABLES:
                conn.execute(f"DELETE FROM {table}")
            applied = 0
            for kind in normalize.KINDS:
                rows = conn.execute(
                    "SELECT h.id, v.raw, h.deleted FROM object_heads h"
                    " JOIN object_versions v ON v.seq = h.seq WHERE h.kind = ? ORDER BY h.seq",
                    (kind,),
                ).fetchall()
                for row in rows:
                    raw = json.loads(row["raw"])
                    conn.execute(
                        "UPDATE object_heads SET content_hash = ? WHERE kind = ? AND id = ?",
                        (content_hash(raw), kind, row["id"]),
                    )
                    # A tombstone still gets a row (marked deleted) so history joins work.
                    normalize.apply(kind, conn, raw, False)
                    if row["deleted"]:
                        normalize.apply(kind, conn, raw, True)
                    applied += 1
        return applied

    # --- sync cursors ------------------------------------------------------------

    def sync_state(self, board_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM sync_state WHERE board_id = ?", (board_id,)
        ).fetchone()

    def save_sync_state(
        self, board_id: str, workspace: str, **fields: str | None
    ) -> None:
        cols = ["board_id", "workspace", *fields]
        values = [board_id, workspace, *fields.values()]
        updates = ", ".join(f"{c} = excluded.{c}" for c in cols[1:])
        self.conn.execute(
            f"INSERT INTO sync_state ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
            f" ON CONFLICT(board_id) DO UPDATE SET {updates}",
            values,
        )

    # --- attachments ------------------------------------------------------------

    def attachment_file(self, attachment_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM attachment_files WHERE attachment_id = ?", (attachment_id,)
        ).fetchone()

    def record_attachment_error(
        self, attachment_id: str, card_id: str, error: str, run_id: int
    ) -> None:
        self.conn.execute(
            "INSERT INTO attachment_errors (attachment_id, card_id, at, sync_run_id, error) VALUES (?, ?, ?, ?, ?)",
            (attachment_id, card_id, utcnow(), run_id, error),
        )
        self.conn.commit()

    def record_attachment_file(
        self,
        attachment_id: str,
        card_id: str,
        local_path: str,
        size: int,
        sha256: str,
        run_id: int,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO attachment_files"
            " (attachment_id, card_id, local_path, bytes, sha256, downloaded_at, sync_run_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (attachment_id, card_id, local_path, size, sha256, utcnow(), run_id),
        )
        self.conn.commit()


def backup_to(
    db_path: Path,
    attachments_dir: Path | None,
    dest: Path,
    progress: Callable[..., None] = lambda *_: None,
    source: sqlite3.Connection | None = None,
) -> tuple[Path, int]:
    """Consistent online copy of the store (committed WAL content included) and,
    if given, the attachment files into `dest`. Returns (store copy, files copied).
    `source` is a connection to copy from when the caller already has one open."""
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / db_path.name
    for suffix in ("", "-wal", "-shm"):
        Path(f"{target}{suffix}").unlink(missing_ok=True)
    progress("copying the store")
    src = source or sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    out = sqlite3.connect(target)
    try:
        src.backup(out)
    finally:
        if source is None:
            src.close()
        out.close()
    copied = 0
    if attachments_dir is not None and attachments_dir.exists():
        total = sum(1 for p in attachments_dir.rglob("*") if p.is_file())
        done = 0

        def copy(src_file: str, dst_file: str) -> str:
            nonlocal done
            if done % 50 == 0:
                progress("copying attachment files", done, total)
            done += 1
            try:
                shutil.copy2(src_file, dst_file)
            except FileNotFoundError:
                # A sync renamed its unfinished download. Files the copied store knows
                # about were complete before it was copied, so none of those is lost.
                if Path(src_file).exists():
                    raise
            return dst_file

        shutil.copytree(
            attachments_dir,
            dest / "attachments",
            dirs_exist_ok=True,
            copy_function=copy,
        )
        copied = sum(1 for p in (dest / "attachments").rglob("*") if p.is_file())
    return target, copied
