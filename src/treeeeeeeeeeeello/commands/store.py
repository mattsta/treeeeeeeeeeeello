"""Store maintenance and audit: backup, rebuild, doctor, status, attachments, calls, history."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from .. import attachments, query, refs
from ..store import Store
from .common import (
    JsonOpt,
    console,
    emit,
    err,
    fail,
    known_ports,
    open_readonly,
    state,
)


def backup(
    dest: Annotated[
        Path,
        typer.Argument(
            help="Target data dir (e.g. data/sandbox); usable with --data-dir."
        ),
    ],
    attachments: Annotated[bool, typer.Option("--attachments/--no-attachments")] = True,
) -> None:
    """Consistent copy of the local store (and attachment files) into another data dir."""
    from ..store import backup_to

    config = state.config()
    if dest.resolve() == config.data_dir.resolve():
        fail("destination is the live data dir")
    target, copied = backup_to(
        config.db_path, config.attachments_dir if attachments else None, dest
    )
    err.print(f"backed up {config.db_path} → {target} ({copied} attachment files)")


def rebuild() -> None:
    """Regenerate current-state tables from the append-only ledger."""
    with Store(state.config().db_path) as store:
        applied = store.rebuild()
    console.print(f"rebuilt current state from {applied} object heads")


def doctor(
    deep: Annotated[
        bool,
        typer.Option(
            "--deep",
            help="Also read every byte: full integrity_check, attachment checksums, "
            "every recorded model call (slower).",
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Check the installation: setup, store, sync, files, machine, models (exit 1 if anything fails)."""
    from .. import doctor as doc

    checks = doc.run(
        state.config(), deep=deep, ports=known_ports(), env_file=state.env_file
    )
    worst = doc.worst(checks)
    if as_json:
        emit({"status": worst, "checks": doc.as_dicts(checks)}, True)
    else:
        marks = {
            "ok": "[green]  ok[/green]",
            "info": "[cyan]info[/cyan]",
            "warn": "[yellow]warn[/yellow]",
            "fail": "[red]FAIL[/red]",
        }
        group = None
        for c in checks:
            if c.group != group:
                group = c.group
                console.print(f"\n[bold]{group}[/bold]")
            console.print(
                f"{marks[c.status]}  {escape(f'{c.name}: {c.detail}')}"
                + (f"\n      → {escape(c.fix)}" if c.fix else "")
            )
        console.print(f"\noverall: {marks[worst]}")
    if worst == "fail":
        raise typer.Exit(1)


def status(as_json: JsonOpt = False) -> None:
    """Object counts, recent sync runs, and per-board sync cursors."""
    info = query.status(open_readonly())
    if as_json:
        emit(info, True)
        return
    emit(
        [{"table": k, "rows": v} for k, v in info["counts"].items()],
        False,
        title="Local store",
    )
    emit(info["last_runs"], False, title="Recent sync runs")
    emit(info["boards"], False, title="Board cursors")


def attachments_cmd(
    missing: Annotated[
        bool, typer.Option("--missing", help="Only files not stored locally.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Uploaded attachments and whether each file is stored locally (stored / missing / failed)."""
    result = attachments.inventory(open_readonly(), missing_only=missing)
    emit(
        result,
        as_json,
        title=f"Attachments ({len(result)})",
        columns=(
            "state",
            "board",
            "card",
            "name",
            "bytes",
            "downloaded_at",
            "errors",
            "last_error",
        ),
    )


def calls(
    run: Annotated[
        int | None, typer.Option(help="Sync run id (default: latest).")
    ] = None,
    limit: int = 50,
    as_json: JsonOpt = False,
) -> None:
    """API calls made by a sync run, with rate-limit headroom per call."""
    emit(query.api_calls(open_readonly(), run, limit), as_json, title="API calls")


def history(
    kind: Annotated[
        str,
        typer.Argument(
            help="board, list, card, label, checklist, custom_field, action, ..."
        ),
    ],
    ref: Annotated[
        str,
        typer.Argument(help="Id; for board/list/card/label/member any ref form works."),
    ],
    as_json: JsonOpt = False,
) -> None:
    """Every recorded version of one object and which fields changed."""
    conn = open_readonly()
    try:
        object_id = refs.resolve_one(conn, kind, ref) if kind in refs.ENTITIES else ref
    except LookupError as exc:
        fail(str(exc))
        return
    emit(query.history(conn, kind, object_id), as_json, title=f"{kind} {object_id}")


def register(app: typer.Typer) -> None:
    app.command()(backup)
    app.command()(rebuild)
    app.command()(doctor)
    app.command()(status)
    app.command("attachments")(attachments_cmd)
    app.command()(calls)
    app.command()(history)
