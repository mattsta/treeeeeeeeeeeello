"""Pins: a card a person put in another column of a rule-defined synthetic board.

A pin is one row in an append-only log; the newest per board and card counts, and
an empty list name takes the pin off. Builds never see pins: they are laid over the
recorded placements when a board is read, so pinning needs no rebuild, survives
every rebuild, and taking a pin off shows the rules' own choice again. Nothing
here touches the real boards.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..store import utcnow

Row = dict[str, Any]


class PinError(ValueError):
    pass


def active(conn: sqlite3.Connection, name: str) -> dict[str, Row]:
    """{card id: newest pin} on a board, without cards whose pin was taken off."""
    try:
        rows = conn.execute(
            "SELECT card_id, list_name, actor, at, max(id) AS id FROM synthetic_pins"
            " WHERE name = ? GROUP BY card_id",
            (name,),
        ).fetchall()
    except sqlite3.OperationalError:  # a read-only store from before pins
        return {}
    return {r["card_id"]: dict(r) for r in rows if r["list_name"] is not None}


def column_order(names: list[str], extra: list[str]) -> list[str]:
    """`names` plus any of `extra` not among them, before the "(leftover)" columns."""
    out = list(dict.fromkeys(names))
    for name in extra:
        if name not in out:
            at = next((i for i, n in enumerate(out) if n.startswith("(")), len(out))
            out.insert(len(out) if name.startswith("(") else at, name)
    return out


def overlay(rows: list[Row], pins: dict[str, Row]) -> list[Row]:
    """Placements with pinned cards moved to the top of their column, newest first.
    `pinned_from` is the column the rules chose (None: not pinned), `rules_pos`
    its position among theirs."""
    pinned = [r for r in rows if r["card_id"] in pins]
    pinned.sort(key=lambda r: -pins[r["card_id"]]["id"])
    columns: dict[str, list[Row]] = {
        n: []
        for n in column_order(
            [r["list_name"] for r in rows],
            [pins[r["card_id"]]["list_name"] for r in reversed(pinned)],
        )
    }
    for r in pinned:
        pin = pins[r["card_id"]]
        columns[pin["list_name"]].append(
            {
                **r,
                "list_name": pin["list_name"],
                "pinned_from": r["list_name"],
                "rules_pos": r["list_pos"],
                "reason": f"pinned here by hand; the rules chose {r['list_name']}"
                f" ({r['reason']})",
            }
        )
    for r in rows:
        if r["card_id"] not in pins:
            columns[r["list_name"]].append(
                {**r, "pinned_from": None, "rules_pos": r["list_pos"]}
            )
    filled = [cards for cards in columns.values() if cards]
    return [
        {**r, "list_pos": list_pos, "pos": pos}
        for list_pos, cards in enumerate(filled)
        for pos, r in enumerate(cards)
    ]


def record(
    conn: sqlite3.Connection, name: str, card_id: str, to: str | None, actor: str
) -> None:
    conn.execute(
        "INSERT INTO synthetic_pins (name, card_id, list_name, actor, at) VALUES (?, ?, ?, ?, ?)",
        (name, card_id, to, actor, utcnow()),
    )
    conn.commit()
