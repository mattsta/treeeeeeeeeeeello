"""The local edit layer: pending, ops, edit, tick, untick, add, note, bulk, undo,
revert, repair, reset."""

from __future__ import annotations

import json
import shlex
import sqlite3
import sys
from collections.abc import Iterable
from typing import Annotated, Any

import typer

from .. import bulk, query, refs
from ..local import LocalError, LocalLayer
from ..store import Store
from .common import (
    REF_HELP,
    BoardOpt,
    JsonOpt,
    console,
    emit,
    err,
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
    position: Annotated[
        int | None,
        typer.Option(
            min=1,
            help="Place in the list, 1 = top (default with --list: the bottom).",
        ),
    ] = None,
    archive: Annotated[bool | None, typer.Option("--archive/--unarchive")] = None,
) -> None:
    """Edit a card locally."""
    store, layer = local_layer()
    with store:
        try:
            card_id = local_card_id(store.conn, card)
            if list_ is not None or position is not None:
                current = layer.card(card_id)
                list_id = (
                    current["list_id"]
                    if list_ is None
                    else refs.resolve_one(
                        store.conn, "list", list_, [current["board_id"]]
                    )
                )
                layer.place_card(card_id, list_id, position)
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


ItemArg = Annotated[
    str,
    typer.Argument(
        metavar="ITEM", help="Checklist item: id, or its name together with --card."
    ),
]
ItemCardOpt = Annotated[
    str | None, typer.Option("--card", help=f"The item's card: {REF_HELP}.")
]


def set_check_item(item: str, card: str | None, state_: str, word: str) -> None:
    store, layer = local_layer()
    with store:
        try:
            card_id = local_card_id(store.conn, card) if card else None
            found = layer.find_check_item(item, card_id)
            if found["state"] == state_:
                console.print(f"already {word}: {found['name']}")
                return
            op_id = layer.update("check_item", found["id"], state=state_)
            console.print(f"{word}: {found['name']} (op {op_id})")
        except (LookupError, LocalError) as exc:
            fail(str(exc))


@local_app.command("tick")
def local_tick(item: ItemArg, card: ItemCardOpt = None) -> None:
    """Mark a checklist item complete."""
    set_check_item(item, card, "complete", "ticked")


@local_app.command("untick")
def local_untick(item: ItemArg, card: ItemCardOpt = None) -> None:
    """Mark a checklist item not complete."""
    set_check_item(item, card, "incomplete", "unticked")


def stdin_refs(text: str) -> list[str]:
    """Card refs from a pipe: one per line, or the JSON that `cards --json` prints."""
    if not text.lstrip().startswith("["):
        return [line.strip() for line in text.splitlines() if line.strip()]
    try:
        return [r if isinstance(r, str) else r["id"] for r in json.loads(text)]
    except (ValueError, KeyError, TypeError) as exc:
        raise LocalError(
            "stdin looks like JSON, but not like the output of `cards --json`"
        ) from exc


def resolve_cards(conn: sqlite3.Connection, card_refs: Iterable[str]) -> list[str]:
    """Every ref resolved, or one error naming all that don't: nothing is half done."""
    found, problems = [], []
    for ref in card_refs:
        try:
            found.append(local_card_id(conn, ref))
        except LookupError as exc:
            problems.append(str(exc))
    if problems:
        raise LocalError("; ".join(problems))
    return list(dict.fromkeys(found))


def op_ranges(op_ids: list[int]) -> list[str]:
    """[4, 5, 6, 9] → ["4-6", "9"], so undoing a big step is a short command."""
    runs: list[list[int]] = []
    for op_id in sorted(op_ids):
        if runs and op_id == runs[-1][1] + 1:
            runs[-1][1] = op_id
        else:
            runs.append([op_id, op_id])
    return [str(a) if a == b else f"{a}-{b}" for a, b in runs]


def parse_op_ranges(texts: list[str]) -> list[int]:
    ids: list[int] = []
    for text in texts:
        first, dash, last = text.partition("-")
        if not first.isdecimal() or (dash and not last.isdecimal()):
            raise LocalError(
                f"{text!r} is not an op id (12) or a range of them (12-40)"
            )
        ids += range(int(first), int(last or first) + 1)
    return ids


def undo_command(op_ids: list[int]) -> str:
    """The command that reverts these ops, against the same store."""
    where: list[str] = []
    if state.config_path:
        where += ["--config", str(state.config_path)]
    if state.data_dir:
        where += ["--data-dir", str(state.data_dir)]
    return shlex.join(
        ["treeeeeeeeeeeello", *where, "local", "undo", *op_ranges(op_ids)]
    )


@local_app.command("bulk")
def local_bulk(
    step: Annotated[
        str, typer.Argument(help=f"What to do to each card: {', '.join(bulk.STEPS)}.")
    ],
    cards: Annotated[
        list[str] | None,
        typer.Argument(
            help=f"Cards: {REF_HELP}, or a local-… id. '-' reads them from stdin, "
            "one per line or as printed by `cards --json`."
        ),
    ] = None,
    to: Annotated[
        str | None, typer.Option(help=f"move: the list to move to ({REF_HELP}).")
    ] = None,
    text: Annotated[str | None, typer.Option(help="note: its text.")] = None,
    board: BoardOpt = None,
    list_: Annotated[
        str | None, typer.Option("--list", help="Choose cards as `cards --list` does.")
    ] = None,
    label: Annotated[
        str | None, typer.Option(help="Choose cards as `cards --label` does.")
    ] = None,
    member: Annotated[
        str | None, typer.Option(help="Choose cards as `cards --member` does.")
    ] = None,
    search: Annotated[
        str | None, typer.Option(help="Choose cards as `cards --search` does.")
    ] = None,
    status_: Annotated[
        str | None,
        typer.Option(
            "--status",
            help="Choose cards as `cards --status` does "
            "(default: open; for unarchive: archived).",
        ),
    ] = None,
    limit: Annotated[
        int | None, typer.Option(min=1, help="At most this many of the filtered cards.")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="List the cards and change nothing.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Archive, unarchive, move or note many cards at once.

    Name the cards, pipe them in, or choose them with the filters of `cards`
    (which match cards as Trello has them). Each card gets its own op; cards that
    can't take the step are skipped with the reason, and the undo command for the
    whole step is printed. Exits 1 if no card could take it."""
    filters = (board, list_, label, member, search, status_)
    filtered = any(f is not None for f in filters)
    piped = "-" in (cards or [])
    if bool(cards) == filtered:
        fail(
            "choose cards by naming them or by filters, not both"
            if cards
            else "choose cards: name them, pipe them in with '-', or use a filter "
            "such as --board or --list"
        )
    if limit is not None and not filtered:
        fail("--limit only applies to cards chosen by filters")
    if to is not None and step != "move":
        fail("--to only applies to move")
    if text is not None and step != "note":
        fail("--text only applies to note")
    if piped and not (yes or dry_run):
        fail("the cards come from stdin, so there is no way to ask: add --yes")
    store, layer = local_layer()
    with store:
        conn = store.conn
        try:
            if filtered:
                status = status_ or ("archived" if step == "unarchive" else "open")
                chosen = [
                    c["id"]
                    for c in query.cards(
                        conn, board, list_, label, member, search, status, limit
                    )
                ]
            else:
                given = [r for r in cards or [] if r != "-"]
                given += stdin_refs(sys.stdin.read()) if piped else []
                chosen = resolve_cards(conn, given)
            if not chosen:
                fail("no cards match")
            list_id = to
            if to is not None:
                boards = {layer.card(c)["board_id"] for c in chosen}
                list_id = refs.resolve_one(conn, "list", to, sorted(boards))
            plan = bulk.run(
                layer, step, chosen, list_id=list_id, text=text, dry_run=True
            )
        except (LookupError, ValueError) as exc:
            fail(str(exc))
            return
        if not dry_run and plan["done"] and not yes:
            skips = f" ({len(plan['skipped'])} skipped)" if plan["skipped"] else ""
            typer.confirm(
                f"{step} {len(plan['done'])} card(s){skips}?", abort=True, err=True
            )
        result = (
            plan
            if dry_run
            else bulk.run(layer, step, chosen, list_id=list_id, text=text)
        )
        names = {c: card_name(layer, c) for c in chosen}
    undo = undo_command(result["ops"]) if result["ops"] else None
    if as_json:
        emit({**result, "dry_run": dry_run, "undo": undo}, True)
    else:
        show_bulk(result, names, dry_run)
        if undo:
            print(f"undo: {undo}")  # plain, so a long command is not wrapped
    if not result["done"]:
        raise typer.Exit(1)


def card_name(layer: LocalLayer, card_id: str) -> str:
    try:
        return layer.card(card_id)["name"]
    except LookupError:
        return ""


def show_bulk(result: dict[str, Any], names: dict[str, str], dry_run: bool) -> None:
    done, skipped = result["done"], result["skipped"]
    if dry_run and done:
        emit(
            [{"card": d["card"], "name": names[d["card"]]} for d in done],
            False,
            title=f"Would {result['op']} ({len(done)})",
        )
    if skipped:
        emit(
            [
                {"card": s["card"], "name": names[s["card"]], "reason": s["reason"]}
                for s in skipped
            ],
            False,
            title=f"Skipped ({len(skipped)})",
        )
    console.print(
        f"{'dry run, nothing changed: ' if dry_run else ''}{result['op']}: "
        f"{len(done)} card(s){' would change' if dry_run else ' done'}, "
        f"{len(skipped)} skipped"
    )


@local_app.command("undo")
def local_undo(
    ops: Annotated[
        list[str],
        typer.Argument(metavar="OP...", help="Op ids (12) or ranges of them (12-40)."),
    ],
    as_json: JsonOpt = False,
) -> None:
    """Revert several ops at once, such as one bulk step.

    Newest first; ops already reverted are skipped. Exits 1 if nothing was reverted."""
    store, layer = local_layer()
    with store:
        try:
            result = bulk.undo(layer, parse_op_ranges(ops))
        except LocalError as exc:
            fail(str(exc))
            return
    if as_json:
        emit(result, True)
    else:
        for skip in result["skipped"]:
            err.print(f"[yellow]skipped[/yellow] op {skip['op']}: {skip['reason']}")
        console.print(
            f"reverted {len(result['reverted'])} op(s), {len(result['skipped'])} skipped"
        )
    if not result["reverted"]:
        raise typer.Exit(1)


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
