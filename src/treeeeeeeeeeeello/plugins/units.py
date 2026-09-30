"""Text units: the pieces of a card that can be embedded or analysed.

A card is not one text. It is a title (a phrase), a description (anything from
empty to a long markdown document), comments (sentences/paragraphs), and
attachments (documents, code). Each kind has a different length profile and
needs a different embedding treatment, so everything downstream works on
units, never on a card's text concatenated and cut to a size.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from statistics import quantiles
from typing import Any

from .. import attachments, markdown

KINDS = ("title", "description", "checklist", "comment", "attachment")


@dataclass(frozen=True)
class Unit:
    card_id: str
    kind: str  # title | description | checklist | comment | attachment
    source_id: str  # card id, checklist id, comment action id, or attachment id
    text: str


def iter_units(
    conn: sqlite3.Connection, card_ids: list[str], data_dir: Path | None = None
) -> Iterator[Unit]:
    """All non-empty units of the given cards. Trello-escaped markdown is
    unescaped; attachments are included when stored locally and textual."""
    marks = ", ".join("?" for _ in card_ids) or "NULL"
    for row in conn.execute(
        f"SELECT id, name, description FROM eff_cards WHERE id IN ({marks})", card_ids
    ):
        if (row["name"] or "").strip():
            yield Unit(row["id"], "title", row["id"], row["name"].strip())
        desc = markdown.unescape_trello(row["description"] or "").strip()
        if desc:
            yield Unit(row["id"], "description", row["id"], desc)
    checklists: dict[str, tuple[str, list[str]]] = {}
    for row in conn.execute(
        f"SELECT cl.id, cl.card_id, cl.name, i.name AS item, i.state FROM checklists cl"
        f" JOIN eff_check_items i ON i.checklist_id = cl.id WHERE cl.card_id IN ({marks}) AND cl.deleted = 0"
        f" ORDER BY cl.card_id, cl.pos, i.pos",
        card_ids,
    ):
        _, lines = checklists.setdefault(
            row["id"], (row["card_id"], [f"Checklist: {row['name'] or ''}"])
        )
        lines.append(
            f"[{'x' if row['state'] == 'complete' else ' '}] {row['item'] or ''}"
        )
    for checklist_id, (card_id, lines) in checklists.items():
        yield Unit(card_id, "checklist", checklist_id, "\n".join(lines))
    for row in conn.execute(
        f"SELECT id, card_id, text FROM comments WHERE card_id IN ({marks})", card_ids
    ):
        text = markdown.unescape_trello(row["text"] or "").strip()
        if text:
            yield Unit(row["card_id"], "comment", row["id"], text)
    if data_dir is None:
        return
    for att in (a for cid in card_ids for a in attachments.for_card(conn, cid)):
        if att.is_local and att.kind in ("markdown", "text"):
            try:
                text = attachments.read_text(
                    attachments.local_file(data_dir, att)
                ).strip()
            except OSError, ValueError, PermissionError:
                continue
            if text:
                yield Unit(att.card_id, "attachment", att.id, text)


def profile(units: list[Unit]) -> list[dict[str, Any]]:
    """Length distribution per unit kind, in characters and whitespace words.
    (Token counts depend on each model's tokenizer and are measured per model.)"""
    out = []
    for kind in KINDS:
        chars = sorted(len(u.text) for u in units if u.kind == kind)
        words = sorted(len(u.text.split()) for u in units if u.kind == kind)
        if not chars:
            out.append({"kind": kind, "units": 0})
            continue

        def pct(values: list[int]) -> dict[str, int]:
            if len(values) < 2:
                return {"p50": values[0], "p90": values[0], "p99": values[0]}
            q = quantiles(values, n=100, method="inclusive")
            return {"p50": round(q[49]), "p90": round(q[89]), "p99": round(q[98])}

        c, w = pct(chars), pct(words)
        out.append(
            {
                "kind": kind,
                "units": len(chars),
                "cards": len({u.card_id for u in units if u.kind == kind}),
                "chars_p50": c["p50"],
                "chars_p90": c["p90"],
                "chars_p99": c["p99"],
                "chars_max": chars[-1],
                "words_p50": w["p50"],
                "words_p90": w["p90"],
                "words_p99": w["p99"],
                "words_max": words[-1],
            }
        )
    return out
