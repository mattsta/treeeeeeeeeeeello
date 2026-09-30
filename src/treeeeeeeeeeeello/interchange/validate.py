"""Validate a TIX document: the JSON Schema (shape), then what a schema can't say
(unique ids, every reference resolves, attachment files exist). Every problem
carries a JSON pointer to the offending value."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

FORMAT = "tix/1"
COLORS = {
    "green",
    "yellow",
    "orange",
    "red",
    "purple",
    "blue",
    "sky",
    "lime",
    "pink",
    "black",
}


@dataclass(frozen=True)
class Problem:
    pointer: str
    message: str
    level: str = "error"  # error: the importer refuses the document · warning: imported, but look

    def __str__(self) -> str:
        return f"{self.level}: {self.pointer or '/'}: {self.message}"


class InvalidDocument(ValueError):
    def __init__(self, problems: list[Problem]):
        self.problems = problems
        errors = [p for p in problems if p.level == "error"]
        super().__init__(
            f"{len(errors)} error(s) in the document; first: {errors[0] if errors else '-'}"
        )


@cache
def schema() -> dict[str, Any]:
    return json.loads(resources.files(__package__).joinpath("schema.json").read_text())


def load(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise InvalidDocument([Problem("", f"not JSON: {exc}")]) from exc
    if not isinstance(doc, dict):
        raise InvalidDocument([Problem("", "the document must be a JSON object")])
    return doc


def _pointer(parts: Any) -> str:
    return "".join(f"/{str(p).replace('~', '~0').replace('/', '~1')}" for p in parts)


def check(doc: dict[str, Any], base_dir: Path | None = None) -> list[Problem]:
    """Every problem with the document (empty: importable as is)."""
    from jsonschema import Draft202012Validator

    problems = [
        Problem(_pointer(e.absolute_path), e.message)
        for e in sorted(
            Draft202012Validator(schema()).iter_errors(doc),
            key=lambda e: list(e.absolute_path),
        )
    ]
    if problems:  # references only make sense once the shape is right
        return problems
    return _references(doc, base_dir)


def _references(doc: dict[str, Any], base_dir: Path | None) -> list[Problem]:
    out: list[Problem] = []

    def unique(items: list[dict], where: str, what: str) -> set:
        seen: set = set()
        for i, item in enumerate(items):
            if item["id"] in seen:
                out.append(
                    Problem(f"{where}/{i}/id", f"duplicate {what} id {item['id']!r}")
                )
            seen.add(item["id"])
        return seen

    def missing(
        what: str, value: Any
    ) -> str:  # "list on this board" → no list 'x' on this board
        noun, _, scope = what.partition(" on ")
        return f"no {noun} {value!r} " + (
            f"on {scope}" if scope else "in this document"
        )

    def refs(values: list, known: set, where: str, what: str) -> None:
        for j, value in enumerate(values):
            if value not in known:
                out.append(Problem(f"{where}/{j}", missing(what, value)))

    def ref(value: Any, known: set, where: str, what: str) -> None:
        if value is not None and value not in known:
            out.append(Problem(where, missing(what, value)))

    people = unique(doc.get("people", []), "/people", "person")
    workspaces = unique(doc.get("workspaces", []), "/workspaces", "workspace")
    unique(doc["boards"], "/boards", "board")
    all_cards: set = set()
    for b, board in enumerate(doc["boards"]):
        at = f"/boards/{b}"
        ref(board.get("workspace"), workspaces, f"{at}/workspace", "workspace")
        refs(board.get("people", []), people, f"{at}/people", "person")
        labels = unique(board.get("labels", []), f"{at}/labels", "label")
        fields = unique(board.get("fields", []), f"{at}/fields", "field")
        lists = unique(board.get("lists", []), f"{at}/lists", "list")
        for i, label in enumerate(board.get("labels", [])):
            color = label.get("color")
            if color and color.split("_")[0] not in COLORS:
                out.append(
                    Problem(
                        f"{at}/labels/{i}/color",
                        f"{color!r} is not a board colour; shown without one",
                        "warning",
                    )
                )
        cards = board.get("cards", [])
        for c, card in enumerate(cards):
            where = f"{at}/cards/{c}"
            if card["id"] in all_cards:
                out.append(
                    Problem(
                        f"{where}/id",
                        f"duplicate card id {card['id']!r} (card ids are unique "
                        "across the whole document)",
                    )
                )
            all_cards.add(card["id"])
            ref(card.get("list"), lists, f"{where}/list", "list on this board")
            refs(
                card.get("labels", []), labels, f"{where}/labels", "label on this board"
            )
            refs(card.get("people", []), people, f"{where}/people", "person")
            for key in card.get("fields", {}):
                ref(key, fields, f"{where}/fields/{key}", "field on this board")
            checklists = card.get("checklists", [])
            unique(checklists, f"{where}/checklists", "checklist")
            for k, checklist in enumerate(checklists):
                items = checklist.get("items", [])
                unique(items, f"{where}/checklists/{k}/items", "item")
                for n, item in enumerate(items):
                    ref(
                        item.get("person"),
                        people,
                        f"{where}/checklists/{k}/items/{n}/person",
                        "person",
                    )
            comments = card.get("comments", [])
            unique(comments, f"{where}/comments", "comment")
            for n, comment in enumerate(comments):
                ref(
                    comment.get("author"),
                    people,
                    f"{where}/comments/{n}/author",
                    "person",
                )
            attachments = card.get("attachments", [])
            unique(attachments, f"{where}/attachments", "attachment")
            for n, att in enumerate(attachments):
                if att.get("file") and base_dir is not None:
                    path = (base_dir / att["file"]).resolve()
                    if not path.is_file():
                        out.append(
                            Problem(
                                f"{where}/attachments/{n}/file",
                                f"file not found: {path}",
                            )
                        )
                    elif base_dir.resolve() not in path.parents:
                        out.append(
                            Problem(
                                f"{where}/attachments/{n}/file",
                                "must be inside the document's folder",
                            )
                        )
        board_cards = {card["id"] for card in cards}
        events = board.get("events", [])
        unique(events, f"{at}/events", "event")
        for e, event in enumerate(events):
            where = f"{at}/events/{e}"
            ref(event.get("card"), board_cards, f"{where}/card", "card on this board")
            ref(event.get("person"), people, f"{where}/person", "person")
            ref(event.get("list"), lists, f"{where}/list", "list on this board")
            ref(
                event.get("from_list"),
                lists,
                f"{where}/from_list",
                "list on this board",
            )
    return out


def require_valid(doc: dict[str, Any], base_dir: Path | None = None) -> list[Problem]:
    """Raise InvalidDocument on any error; return the warnings."""
    problems = check(doc, base_dir)
    if any(p.level == "error" for p in problems):
        raise InvalidDocument(problems)
    return problems
