"""One step applied to many cards: archive, unarchive, move, or note.

One op per card, so each edit is broadcast and revertible on its own. A card
that can't take the step is skipped with the reason; the op ids of the rest
come back, and `undo` reverts them as one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .local import LocalError, LocalLayer, LocalNotFound

STEPS = ("archive", "unarchive", "move", "note")

Record = dict[str, Any]


def check_step(
    layer: LocalLayer, step: str, list_id: str | None = None, text: str | None = None
) -> str | None:
    """Refuse a step that could not work on any card. A move returns its board."""
    if step not in STEPS:
        raise LocalError(f"unknown bulk step {step!r}; one of {sorted(STEPS)}")
    if step == "note" and not (text or "").strip():
        raise LocalError("a note needs text")
    if step != "move":
        return None
    if not list_id:
        raise LocalError("choose a list to move to")
    row = layer.conn.execute(
        "SELECT board_id FROM lists WHERE id = ?", (list_id,)
    ).fetchone()
    if row is None:
        raise LocalNotFound(f"no list {list_id!r}")
    return row[0]


def _refuse(card: Record, step: str, list_id: str | None, board_id: str | None) -> None:
    """Raise the reason `card` can't take the step, if there is one."""
    if step == "archive" and card["closed"]:
        raise LocalError("already archived")
    if step == "unarchive" and not card["closed"]:
        raise LocalError("not archived")
    if step == "move":
        if card["board_id"] != board_id:
            raise LocalError("on another board than that list")
        if card["list_id"] == list_id:
            raise LocalError("already in that list")


def run(
    layer: LocalLayer,
    step: str,
    card_ids: Iterable[str],
    *,
    list_id: str | None = None,
    text: str | None = None,
    check: Callable[[str], None] | None = None,
    dry_run: bool = False,
) -> Record:
    """Apply `step` to each card once, in the order given.

    `check(card_id)` runs before a card is archived, unarchived or moved, and
    raises LocalError to have it skipped (the web refuses a card someone else is
    editing). `dry_run` writes nothing: `done` then lists the cards that would
    take the step, with no op.
    """
    board_id = check_step(layer, step, list_id, text)
    done: list[Record] = []
    skipped: list[Record] = []
    for card_id in dict.fromkeys(card_ids):
        try:
            card = layer.card(card_id)
            if check is not None and step != "note":
                check(card_id)
            _refuse(card, step, list_id, board_id)
            op_id = None
            if not dry_run:
                if step == "note":
                    op_id = layer.add_note(card_id, text or "")
                elif step == "move":
                    op_id = layer.place_card(card_id, str(list_id))
                else:
                    op_id = layer.update("card", card_id, closed=int(step == "archive"))
            done.append({"card": card_id, "op": op_id})
        except (LookupError, LocalError) as exc:
            skipped.append({"card": card_id, "reason": str(exc)})
    return {
        "op": step,
        "done": done,
        "skipped": skipped,
        "ops": [d["op"] for d in done if d["op"] is not None],
    }


def undo(layer: LocalLayer, op_ids: Iterable[int]) -> Record:
    """Revert the ops of one step, newest first; already-reverted ones are skipped."""
    reverted: list[int] = []
    skipped: list[Record] = []
    for op_id in sorted(set(op_ids), reverse=True):
        try:
            layer.revert(op_id)
            reverted.append(op_id)
        except (LookupError, LocalError) as exc:
            skipped.append({"op": op_id, "reason": str(exc)})
    return {"reverted": reverted, "skipped": skipped}
