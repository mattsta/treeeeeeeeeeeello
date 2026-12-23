"""Reading the store: boards, lists, cards, search, card, changes, sql, export."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from .. import history, query, refs
from ..store import Store
from .common import (
    REF_HELP,
    BoardOpt,
    JsonOpt,
    console,
    embedding_profiles,
    emit,
    err,
    fail,
    open_readonly,
    state,
)


def boards(
    all_: Annotated[bool, typer.Option("--all", help="Include closed boards.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Boards in the local store."""
    emit(
        query.boards(open_readonly(), include_closed=all_),
        as_json,
        title="Boards",
        columns=(
            "ref",
            "name",
            "lists",
            "open_cards",
            "archived_cards",
            "date_last_activity",
        ),
    )


def lists(
    board: BoardOpt = None,
    all_: Annotated[
        bool, typer.Option("--all", help="Include archived lists.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Lists in board order (all boards unless --board)."""
    try:
        emit(
            query.lists(open_readonly(), board, include_closed=all_),
            as_json,
            title="Lists",
        )
    except LookupError as exc:
        fail(str(exc))


def cards(
    board: BoardOpt = None,
    list_: Annotated[
        str | None, typer.Option("--list", help=f"List: {REF_HELP}. Scoped by --board.")
    ] = None,
    label: Annotated[
        str | None, typer.Option(help="Label name, color, or id. Scoped by --board.")
    ] = None,
    member: Annotated[
        str | None, typer.Option(help="Member username, full name, or id.")
    ] = None,
    search: Annotated[
        str | None, typer.Option(help="Substring of name or description.")
    ] = None,
    status_: Annotated[
        str,
        typer.Option("--status", help="open | archived | all | overdue | due-complete"),
    ] = "open",
    limit: int | None = None,
    as_json: JsonOpt = False,
) -> None:
    """Cards matching every given filter. The `ref` column feeds `card <ref>`."""
    try:
        result = query.cards(
            open_readonly(), board, list_, label, member, search, status_, limit
        )
    except (LookupError, ValueError) as exc:
        fail(str(exc))
        return
    emit(
        result,
        as_json,
        title=f"Cards ({len(result)})",
        columns=(
            "ref",
            "board",
            "list",
            "name",
            "labels",
            "due",
            "checklist",
            "comments",
        ),
    )


def search(
    q: Annotated[
        str,
        typer.Argument(
            help="Text or any ref form (shortLink, id, id suffix, URL, name)."
        ),
    ],
    limit: int = 25,
    semantic: Annotated[
        bool,
        typer.Option(
            "--semantic", help="Search by meaning with every embedding model."
        ),
    ] = False,
    template: Annotated[
        str, typer.Option(help="Card text template for --semantic (T0–T5).")
    ] = "T3",
    as_json: JsonOpt = False,
) -> None:
    """Search cards, boards, attachment file names, and comments at once (or by meaning with --semantic)."""
    if semantic:
        from ..plugins import semantic as semantic_search

        with Store(state.config().db_path) as store:
            result = semantic_search.search(
                store.conn, embedding_profiles(None), q, template, k=min(limit, 25)
            )
        if as_json:
            emit(result, True)
            return
        for name, hits in result["profiles"].items():
            emit(
                [
                    {
                        "sim": h["similarity"],
                        "agree": f"{h['agreement']}/{len(result['profiles'])}",
                        "ref": h["card"].get("short_link"),
                        "board": h["card"].get("board"),
                        "name": h["card"].get("name"),
                    }
                    for h in hits
                ],
                False,
                title=f"{name} ({template}) · query call #{result['query_calls'].get(name)}",
            )
        for name, error in result["errors"].items():
            err.print(f"[red]{name}:[/red] {error}")
        return
    found = query.search(open_readonly(), q, limit)
    if as_json:
        emit(found, True)
        return
    if found["exact"]:
        console.print(
            f"exact {found['exact']['kind']} match: [bold]{found['exact']['id']}[/bold]"
        )
    for key, columns in (
        ("boards", ("ref", "name")),
        ("cards", ("ref", "board", "list", "name")),
        ("attachments", ("card_ref", "board", "card", "name", "stored")),
        ("comments", ("card_ref", "board", "card", "username", "text")),
    ):
        if found[key]:
            emit(found[key], False, title=key.title(), columns=columns)
    if not any(found[k] for k in ("boards", "cards", "attachments", "comments")):
        console.print("[dim]no matches[/dim]")


def card(
    selector: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}.")],
    as_json: JsonOpt = False,
) -> None:
    """Everything known about one card."""
    try:
        detail = query.card_detail(open_readonly(), selector)
    except LookupError as exc:
        fail(str(exc))
        return
    if as_json:
        emit(detail, True)
        return
    nested = {
        k: detail.pop(k)
        for k in (
            "members",
            "checklists",
            "custom_fields",
            "attachments",
            "comments",
            "activity",
        )
    }
    emit(detail, False, title=detail["name"])
    for checklist in nested.pop("checklists"):
        emit(checklist["items"], False, title=f"Checklist: {checklist['name']}")
    for name, records in nested.items():
        if records:
            emit(records, False, title=name.replace("_", " ").title())


def changes(
    kind: Annotated[
        str | None, typer.Option(help=f"One of: {', '.join(history.KINDS)}.")
    ] = None,
    board: BoardOpt = None,
    run: Annotated[
        int | None, typer.Option(help="Only what this sync or import run recorded.")
    ] = None,
    before: Annotated[
        int | None,
        typer.Option(help="Continue below this version (the last page's lowest #)."),
    ] = None,
    limit: Annotated[int, typer.Option(min=1)] = history.PAGE,
    as_json: JsonOpt = False,
) -> None:
    """What changed lately: recorded versions across the store, newest first."""
    if kind is not None and kind not in history.KINDS:
        fail(f"unknown kind {kind!r}; one of: {', '.join(history.KINDS)}")
    conn = open_readonly()
    try:
        board_id = refs.resolve_one(conn, "board", board) if board else None
        summary = history.run_summary(conn, run) if run is not None else None
    except LookupError as exc:
        fail(str(exc))
        return
    page = history.recent(conn, kind, board_id, run, before, limit)
    if as_json:
        emit({**page, "run": summary}, True)
        return
    emit(
        [
            {
                "#": v["seq"],
                "seen": v["observed_at"],
                "run": v["run_id"],
                "kind": v["kind"],
                "id": v["id"],
                "name": escape(v["title"]),
                "board": escape(v["board"] or ""),
                "change": v["event"]
                if v["event"] == "created" or not v["changes"]
                else v["event"]
                + ": "
                + escape(", ".join(c["label"] for c in v["changes"])),
            }
            for v in page["versions"]
        ],
        False,
        title="What changed"
        + (f" in run #{run} ({summary['name']})" if summary else ""),
    )
    if page["next"]:
        console.print(f"[dim]more: --before {page['next']}[/dim]")


def sql(statement: str, as_json: JsonOpt = False) -> None:
    """Run a read-only SQL query against the local store."""
    try:
        emit(query.rows(open_readonly(), statement), as_json)
    except sqlite3.Error as exc:
        fail(str(exc))


def export(
    out: Annotated[
        Path, typer.Option(help="Output JSON file ('-' for stdout).")
    ] = Path("-"),
) -> None:
    """Export current state as nested boards → lists → cards JSON."""
    from ..interchange import exports

    text = exports.store_text(open_readonly())
    if str(out) == "-":
        print(text)
    else:
        out.write_text(text)
        err.print(f"wrote {out}")


def register(app: typer.Typer) -> None:
    app.command()(boards)
    app.command()(lists)
    app.command()(cards)
    app.command()(search)
    app.command()(card)
    app.command()(changes)
    app.command()(sql)
    app.command()(export)
