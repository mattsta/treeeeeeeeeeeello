"""The local edit layer: pending, ops, edit, add, note, revert, repair, reset."""

from __future__ import annotations

import sqlite3
from typing import Annotated

import typer

from .. import query, refs
from ..local import LocalError, LocalLayer
from ..store import Store
from .common import (
    REF_HELP,
    BoardOpt,
    JsonOpt,
    console,
    emit,
    fail,
    state,
)

local_app = typer.Typer(
    no_args_is_help=True,
    help="Local edits layered over the mirror (never sent to Trello).",
)


def local_layer() -> tuple[Store, LocalLayer]:
    store = Store(state.config().db_path)
    return store, LocalLayer(store.conn, actor="cli")


@local_app.command("pending")
def local_pending(board: BoardOpt = None, as_json: JsonOpt = False) -> None:
    """Fields where local state differs from the Trello mirror."""
    store, layer = local_layer()
    with store:
        board_ids = query.board_scope(store.conn, board)
        result = [
            p
            for p in layer.pending()
            if board_ids is None or p["board_id"] in board_ids
        ]
    emit(
        result,
        as_json,
        title="Pending local changes",
        columns=("kind", "id", "label", "field", "trello", "local", "trello_moved"),
    )


@local_app.command("ops")
def local_ops(limit: int = 50, as_json: JsonOpt = False) -> None:
    """The append-only local edit log, newest first."""
    store, layer = local_layer()
    with store:
        emit(
            layer.ops(limit),
            as_json,
            title="Local ops",
            columns=(
                "id",
                "at",
                "actor",
                "op",
                "kind",
                "target_id",
                "payload",
                "reverted",
            ),
        )


def local_card_id(conn: sqlite3.Connection, ref: str) -> str:
    return ref if ref.startswith("local-") else refs.resolve_one(conn, "card", ref)


@local_app.command("edit")
def local_edit(
    card: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}, or a local-… id.")],
    name: str | None = None,
    description: str | None = None,
    list_: Annotated[
        str | None,
        typer.Option(
            "--list", help="Move to this list (ref; scoped to the card's board)."
        ),
    ] = None,
    archive: Annotated[bool | None, typer.Option("--archive/--unarchive")] = None,
) -> None:
    """Edit a card locally."""
    store, layer = local_layer()
    with store:
        try:
            card_id = local_card_id(store.conn, card)
            if list_ is not None:
                list_id = refs.resolve_one(
                    store.conn, "list", list_, [layer.card(card_id)["board_id"]]
                )
                layer.move_card(card_id, list_id, prev_id=None, next_id=None)
            fields = {
                k: v
                for k, v in (("name", name), ("description", description))
                if v is not None
            }
            if archive is not None:
                fields["closed"] = int(archive)
            if fields:
                layer.update("card", card_id, **fields)
        except (LookupError, LocalError) as exc:
            fail(str(exc))
            return
    console.print(f"updated {card_id}")


@local_app.command("add")
def local_add(
    list_: Annotated[str, typer.Argument(metavar="LIST", help=f"List: {REF_HELP}.")],
    name: str,
    board: BoardOpt = None,
) -> None:
    """Create a local-only card at the bottom of a list."""
    store, layer = local_layer()
    with store:
        try:
            list_id = refs.resolve_one(
                store.conn, "list", list_, query.board_scope(store.conn, board)
            )
            console.print(f"created {layer.create_card(list_id, name)}")
        except (LookupError, LocalError) as exc:
            fail(str(exc))


@local_app.command("note")
def local_note(
    card: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}, or a local-… id.")],
    text: str,
) -> None:
    """Attach a local note to a card."""
    store, layer = local_layer()
    with store:
        try:
            console.print(
                f"note op {layer.add_note(local_card_id(store.conn, card), text)}"
            )
        except (LookupError, LocalError) as exc:
            fail(str(exc))


@local_app.command("revert")
def local_revert(op_id: int) -> None:
    """Revert one local op (by appending a revert op)."""
    store, layer = local_layer()
    with store:
        try:
            console.print(f"reverted op {op_id} with op {layer.revert(op_id)}")
        except LocalError as exc:
            fail(str(exc))


@local_app.command("repair")
def local_repair() -> None:
    """Rewrite the local patch table from the op log (when `doctor` says they disagree)."""
    store, layer = local_layer()
    try:
        differed = layer.repair()
    finally:
        store.close()
    console.print(
        f"local patches rewritten from the op log ({differed} row(s) differed)"
    )


@local_app.command("reset")
def local_reset(
    card: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}, or a local-… id.")],
) -> None:
    """Revert every local edit on a card, returning it to Trello's state."""
    store, layer = local_layer()
    with store:
        try:
            card_id = local_card_id(store.conn, card)
            console.print(f"reverted {layer.reset('card', card_id)} ops on {card_id}")
        except (LookupError, LocalError) as exc:
            fail(str(exc))


def register(app: typer.Typer) -> None:
    app.add_typer(local_app, name="local")
