"""The report command: the same figures as /report."""

from __future__ import annotations

from typing import Annotated

import typer

from .. import refs
from ..local import ensure_layer
from .common import (
    BoardOpt,
    JsonOpt,
    console,
    emit,
    fail,
    open_readonly,
    state,
)


def report_cmd(
    workspace: Annotated[
        str | None, typer.Option(help="Workspace id (default: all open boards).")
    ] = None,
    board: BoardOpt = None,
    cards: Annotated[
        str | None,
        typer.Option(
            "--cards",
            help="List the cards behind one metric "
            "(e.g. stale:year, due:overdue, activity:2026-09:moved).",
        ),
    ] = None,
    grain: Annotated[
        str, typer.Option(help="Activity periods: month or year.")
    ] = "month",
    as_json: JsonOpt = False,
) -> None:
    """What is there, what is alive, what is stuck (same figures as /report)."""
    from .. import report as reports

    conn = open_readonly()
    ensure_layer(state.config().db_path)
    try:
        sc = reports.scope(conn, workspace, board)
        if cards:
            emit(
                reports.cards(conn, sc.board_ids, cards),
                as_json,
                title=f"{reports.describe(cards)} · {sc.label}",
                columns=(
                    "ref",
                    "name",
                    "board",
                    "list",
                    "date_last_activity",
                    "due",
                    "open_items",
                ),
            )
            return
        data = reports.build(conn, sc, grain)
    except (reports.ReportError, refs.RefError) as exc:
        fail(str(exc))
        return
    if as_json:
        emit(data, True)
        return
    t = data["totals"]
    console.print(
        f"[bold]{data['scope']}[/bold]: {t['boards']} boards, {t['lists']} lists, {t['open']} open cards "
        f"({t['stale']} with no activity for {data['stale_days']}+ days), {t['archived']} archived, "
        f"{t['local']} changed locally"
    )
    emit(
        [
            {"metric": s["key"], "last active": s["label"], "cards": s["count"]}
            for s in data["stale"]
        ],
        False,
        title="Open cards by last activity",
    )
    emit(
        [
            {"metric": d["key"], "due": d["label"], "cards": d["count"]}
            for d in data["due"]
        ],
        False,
        title="Due dates",
    )
    emit(
        [
            {
                k: b[k]
                for k in (
                    "name",
                    "open",
                    "stale",
                    "active_30d",
                    "created_30d",
                    "archived",
                    "last_activity",
                )
            }
            for b in data["boards"]
        ],
        False,
        title="Boards",
    )
    periods = data["activity"]["periods"][-12:]
    emit(
        [
            {
                "period": p["period"],
                "created": p["created"],
                "cards active": p["cards_active"],
                **p["kinds"],
            }
            for p in periods
        ],
        False,
        title=f"Activity (last {len(periods)} {grain}s)",
    )


def register(app: typer.Typer) -> None:
    app.command("report")(report_cmd)
