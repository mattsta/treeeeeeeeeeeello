"""Backups: list, create, verify, prune, restore, and the automatic schedule."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

import typer
from rich.markup import escape

from .. import backups, schedule
from ..config import ConfigError
from ..store import SyncBusy
from .common import JsonOpt, console, emit, err, fail, state

backups_app = typer.Typer(
    no_args_is_help=True,
    help="Backups in data/backups: list, create, verify, prune, restore; the schedule.",
)

YesOpt = Annotated[bool, typer.Option("--yes", "-y", help="Don't ask first.")]


def register(app: typer.Typer) -> None:
    app.add_typer(backups_app, name="backups")


@contextmanager
def _explained() -> Iterator[None]:
    try:
        yield
    except (
        backups.BackupError,
        ConfigError,
        SyncBusy,
        LookupError,
        ValueError,
        OSError,
        sqlite3.Error,
    ) as exc:
        fail(escape(str(exc)))  # else rich swallows [schedule], [Errno 28], …


def _progress(message: str, done: int | None = None, total: int | None = None) -> None:
    err.print(f"  {message}" + (f" ({done}/{total})" if total else ""))


def _megabytes(size: int) -> str:
    return f"{size / 1e6:.1f} MB"


@backups_app.command("list")
def backups_list(as_json: JsonOpt = False) -> None:
    """Every backup, newest first: when, how big, and why it was made."""
    with _explained():
        found = [b.view() for b in backups.list_backups(state.config())]
    if not as_json:
        found = [{**b, "size": _megabytes(b["bytes"])} for b in found]
    emit(
        found,
        as_json,
        title="Backups",
        columns=(
            "name",
            "kind",
            "created_at",
            "size",
            "schema_version",
            "attachments",
            "damaged",
        ),
    )


@backups_app.command("create")
def backups_create(
    attachments: Annotated[
        bool,
        typer.Option(
            "--attachments/--no-attachments", help="Copy the attachment files too."
        ),
    ] = True,
    as_json: JsonOpt = False,
) -> None:
    """Back up the store and attachment files into data/backups, and check the copy."""
    with _explained():
        made = backups.create(
            state.config(), attachments=attachments, progress=_progress
        )
        emit(made.view(), as_json, title="Backup")


@backups_app.command("verify")
def backups_verify(
    names: Annotated[
        list[str] | None,
        typer.Argument(help="Backup names, or directories (default: every backup)."),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Check backups against their manifests, changing nothing (exit 1 if one is bad)."""
    with _explained():
        config = state.config()
        chosen = (
            [backups.find(config, n, anywhere=True) for n in names]
            if names
            else backups.list_backups(config)
        )
        results = [backups.verify(b, _progress) for b in chosen]
    if as_json:
        emit(results, True)
    else:
        rows = [
            {
                "name": r["name"],
                "result": "ok" if r["ok"] else "BAD",
                "schema": r["schema_version"],
                "rows": sum(r["tables"].values()),
                "details": "; ".join([*r["problems"], *r["notes"]]),
            }
            for r in results
        ]
        emit(rows, False, title="Verified backups")
    if not all(r["ok"] for r in results):
        raise typer.Exit(1)


@backups_app.command("prune")
def backups_prune(
    keep: Annotated[
        int | None,
        typer.Option(
            min=1, help="Scheduled backups to keep (default: backup_keep in config)."
        ),
    ] = None,
    yes: YesOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Delete old scheduled backups: never others, and never the newest good one."""
    with _explained():
        config = state.config()
        keep = keep or config.schedule.backup_keep
        if keep is None:
            raise ValueError("say how many with --keep, or set [schedule] backup_keep")
        old, spared = backups.to_prune(config, keep, _progress)
    if spared:
        err.print(f"keeping {spared}: every newer scheduled backup is bad")
    names = [b.name for b in old]
    if old and not yes:
        for b in old:
            err.print(f"  {b.name}  {b.created_at}  {_megabytes(b.size)}")
        typer.confirm(f"Delete these {len(old)} backup(s)?", abort=True, err=True)
    with _explained():
        deleted = backups.prune(config, keep, set(names), _progress) if old else []
    if as_json:
        emit({"keep": keep, "deleted": deleted, "spared": spared}, True)
    else:
        console.print(f"deleted {len(deleted)} backup(s)")


@backups_app.command("restore")
def backups_restore(
    name: Annotated[
        str, typer.Argument(help="Backup name, or a directory made by `backup DEST`.")
    ],
    yes: YesOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Replace the live store with a backup. The current one is backed up first, and
    put back if anything fails. Stop the web server before."""
    with _explained():
        config = state.config()
        backup = backups.find(config, name, anywhere=True)
    if not yes:
        typer.confirm(
            f"Replace {config.db_path} with the backup from {backup.created_at}?"
            " Everything recorded since then, local edits included, will only be in the"
            " safety backup.",
            abort=True,
            err=True,
        )
    with _explained():
        result = backups.restore(config, name, _progress)
    emit(result, as_json, title="Restored")


@backups_app.command("schedule")
def backups_schedule(as_json: JsonOpt = False) -> None:
    """Last and next automatic sync and backup, and the last failure of each."""
    with _explained():
        config = state.config()
        status = schedule.status(config)
        running = [
            p.name for p in backups.servers(config) if "--read-only" not in p.command
        ]
    if as_json:
        emit({**status, "servers": running}, True)
        return
    rows = []
    for kind in (schedule.SYNC, schedule.BACKUP):
        plan = status[kind]
        failure = plan["last_failure"]
        rows.append(
            {
                "what": kind,
                "every": f"{plan['every_hours']:g} h" if plan["every_hours"] else "–",
                "last": plan["last"] or "never",
                "next": plan["note"]
                or ("due now" if plan["due"] else plan["next"] or "never"),
                "failed in a row": plan["failures"],
                "last failure": escape(f"{failure['at']} {failure['error']}")
                if failure
                else "",
            }
        )
    emit(rows, False, title="Schedule")
    if not running and any(status[k]["every_hours"] for k in ("sync", "backup")):
        err.print(
            "no web server is running for this data dir, so nothing runs by itself"
        )
