"""Ingestion: fetch-all and its alias sync."""

from __future__ import annotations

from typing import Annotated

import typer

from ..client import TrelloError
from ..config import ConfigError
from ..store import Store, SyncBusy
from ..sync import WorkspaceSync
from .common import (
    JsonOpt,
    client,
    emit,
    err,
    fail,
    state,
)


def fetch_all(
    workspace: Annotated[
        list[str] | None,
        typer.Option(
            help="Workspace name from the config file (repeatable; default: all configured)."
        ),
    ] = None,
    full: Annotated[
        bool,
        typer.Option(help="Refetch every board and all actions, ignoring cursors."),
    ] = False,
    board: Annotated[
        list[str] | None,
        typer.Option(help="Limit to board id/shortLink/name (repeatable)."),
    ] = None,
    attachments: Annotated[
        bool | None,
        typer.Option(
            "--attachments/--no-attachments",
            help="Download uploaded attachment files (default: from config).",
        ),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Sync workspaces into the local store (incremental unless --full)."""
    try:
        config = state.config()
        selected = [
            config.workspace(name) for name in (workspace or sorted(config.workspaces))
        ]
    except ConfigError as exc:
        fail(str(exc))
        return
    if not selected:
        fail(
            "no workspaces configured; copy workspaces.config.example.toml to workspaces.config.toml and list yours"
        )
    summaries = []
    with client() as trello, Store(config.db_path) as store:
        for ws in selected:
            err.print(f"[bold]{ws.name}[/bold] ({ws.organization})")
            sync = WorkspaceSync(
                trello, store, config, ws, progress=lambda m, *_: err.print(f"  {m}")
            )
            try:
                report = sync.run(
                    full=full,
                    board_selectors=tuple(board or ()),
                    download_attachments=attachments,
                )
            except (TrelloError, SyncBusy) as exc:
                fail(f"{ws.name}: {exc}")
                return
            summary = {
                "workspace": ws.name,
                **{k: v for k, v in vars(report).items() if k != "boards_skipped"},
            }
            summary["boards_skipped"] = len(report.boards_skipped)
            summaries.append(summary)
    emit(summaries[0] if len(summaries) == 1 else summaries, as_json, title="Sync")


def register(app: typer.Typer) -> None:
    app.command("fetch-all")(fetch_all)
    app.command("sync", help="Alias for fetch-all.")(fetch_all)
