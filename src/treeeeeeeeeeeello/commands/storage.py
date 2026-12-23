"""Store size: what takes the space, compressing recorded model calls, vacuum."""

from __future__ import annotations

from typing import Annotated, Any

import typer

from ..store import ensure_schema
from .common import JsonOpt, console, emit, err, fail, state

SHOWN = 15  # tables and indexes listed without --all

storage_app = typer.Typer(
    no_args_is_help=True,
    help="What takes up disk space, and how to get some back without losing anything.",
)


def register(app: typer.Typer) -> None:
    app.add_typer(storage_app, name="storage")


def _config():
    config = state.config()
    if not config.db_path.exists():
        fail(f"no local store at {config.db_path}; run `treeeeeeeeeeeello fetch-all`")
    ensure_schema(config.db_path)
    return config


def _say(message: str, *_: Any) -> None:
    err.print(f"  {message}")


@storage_app.command("size")
def storage_size(
    all_: Annotated[
        bool, typer.Option("--all", help="Every table and index, however small.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Bytes and rows per table and index, and every other file of this installation."""
    from .. import storage

    found = storage.size(_config())
    if as_json:
        emit(found, True)
        return
    human = storage.human
    file_bytes = found["store"]["file_bytes"] or 1
    shown = found["tables"] if all_ else found["tables"][:SHOWN]
    emit(
        [
            {
                "name": o["name"],
                "type": o["type"],
                "rows": o["rows"],
                "size": human(o["bytes"]),
                "of store": f"{100 * o['bytes'] / file_bytes:.1f}%",
            }
            for o in shown
        ],
        False,
        title=f"Store: {human(file_bytes)}, {found['method']}",
    )
    if hidden := len(found["tables"]) - len(shown):
        console.print(f"[dim]{hidden} smaller ones not shown (--all)[/dim]")
    emit(
        [
            {"name": "write-ahead log", "size": human(found["store"]["wal_bytes"])},
            {
                "name": "free inside the store",
                "size": human(found["store"]["free_bytes"]),
            },
            *(
                {
                    "name": f"{f['name']} (files: {f['files']})",
                    "size": human(f["bytes"]),
                }
                for f in found["files"]
            ),
            *(
                {"name": f"model {m['name']}", "size": human(m["bytes"])}
                for m in found["models"]
            ),
        ],
        False,
        title=f"Everything: {human(found['total_bytes'])}",
    )
    b = found["bodies"]
    console.print(
        f"recorded model bodies: {b['uncompressed']} uncompressed "
        f"({human(b['uncompressed_bytes'])}), {b['compressed']} compressed "
        f"({human(b['compressed_bytes'])})"
        + ("; `storage compact` compresses them" if b["uncompressed"] else "")
    )


@storage_app.command("compact")
def storage_compact(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Only estimate the saving, from a sample."),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Compress recorded model requests and responses, losing nothing.

    Every body is decompressed and compared with the original before it is replaced.
    Works beside a running server; interrupted, the next run does the rest."""
    from .. import storage

    db = _config().db_path
    try:
        result = storage.estimate(db) if dry_run else storage.compact(db, _say)
    except (storage.StorageError, storage.sqlite3.Error) as exc:
        fail(str(exc))
        return
    except KeyboardInterrupt:
        fail("interrupted; what was compressed stays so, run it again for the rest")
        return
    emit(
        result if as_json else storage.readable(result),
        as_json,
        title="Estimate, nothing changed" if dry_run else "Compressed",
    )
    if not (dry_run or as_json) and result["reclaimable_bytes"]:
        console.print(
            "the freed space is reused by the store; `storage vacuum` gives it back to the disk"
        )


@storage_app.command("vacuum")
def storage_vacuum(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Only show what it would give back.")
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Rebuild the store file without its free space.

    Refused while a web server or a sync uses the store, or without enough free disk."""
    from .. import storage

    config = _config()
    plan = storage.vacuum_plan(config)
    if dry_run:
        emit(
            plan if as_json else storage.readable(plan),
            as_json,
            title="Vacuum, nothing changed",
        )
        return
    try:
        if not plan["blockers"] and not yes:
            typer.confirm(
                f"Rewrite the {storage.human(plan['file_bytes'])} store to give back about "
                f"{storage.human(plan['reclaimable_bytes'])}?",
                abort=True,
                err=True,
            )
        result = storage.vacuum(config, _say)
    except storage.StorageError as exc:
        fail(str(exc))
        return
    emit(result if as_json else storage.readable(result), as_json, title="Vacuumed")
