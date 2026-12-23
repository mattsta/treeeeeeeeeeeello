"""CSV: one row per card, from any spreadsheet or tool export (Asana, Notion,
Jira and GitHub projects all export CSV).

Columns are found by common header names (case-insensitive); override any with
-o map.<field>=<Header>. Fields: id, board, list, title, description, labels,
people, due, done, created, url. Labels and people are split on , or ;.
Without an id column, rows are numbered: ids then only stay stable while rows
keep their order (the document says so under source.x.warnings).
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, ClassVar

from . import Adapter, AdapterError, iso_time, slugify

HEADERS = {
    "id": ("id", "key", "issue key", "task id", "#", "number"),
    "board": ("board", "project", "workspace"),
    "list": ("list", "status", "column", "state", "section", "stage"),
    "title": ("title", "name", "summary", "task", "task name", "card"),
    "description": ("description", "body", "notes", "details"),
    "labels": ("labels", "tags", "label", "tag"),
    "people": ("people", "assignee", "assignees", "owner", "assigned to"),
    "due": ("due", "due date", "deadline", "due on"),
    "done": ("done", "completed", "complete", "is done"),
    "created": ("created", "created at", "created on", "date created"),
    "url": ("url", "link"),
}
TRUE = {"1", "true", "yes", "y", "x", "done", "✓", "completed"}


class CsvTasks(Adapter):
    name = "csv"
    system = "csv"
    description = "CSV, one card per row (columns found by header; -o map.list=Status to override)"
    input_help = "a .csv file"
    options: ClassVar[dict[str, str]] = {
        "key": "source key (default: csv-<file name>)",
        "board": "board name when there is no board column",
        "map.<field>": "header of a column (fields: " + ", ".join(HEADERS) + ")",
        "delimiter": "column separator (default: detected)",
    }

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        bad = [
            k
            for k in options
            if k not in ("key", "board", "delimiter")
            and not (k.startswith("map.") and k[4:] in HEADERS)
        ]
        if bad:
            raise AdapterError(
                f"unknown option(s) {bad}; this adapter takes: "
                + "; ".join(f"{k} ({v})" for k, v in self.options.items())
            )
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            raise AdapterError(f"{path} is empty")
        delimiter = (
            options.get("delimiter")
            or csv.Sniffer().sniff(text.splitlines()[0], ",;\t|").delimiter
        )
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delimiter))
        headers = {h.strip().lower(): h for h in (rows[0].keys() if rows else [])}
        column: dict[str, str | None] = {}
        for fieldname, names in HEADERS.items():
            chosen = options.get(f"map.{fieldname}")
            if chosen is not None and chosen.lower() not in headers:
                raise AdapterError(
                    f"map.{fieldname}={chosen!r}: no such column; columns: {list(headers.values())}"
                )
            column[fieldname] = (
                headers.get(chosen.lower())
                if chosen
                else next((headers[n] for n in names if n in headers), None)
            )
        if column["title"] is None:
            raise AdapterError(
                f"no title column (looked for {HEADERS['title']}); use -o map.title=<Header>"
            )

        def cell(row: dict[str, str], fieldname: str) -> str:
            col = column[fieldname]
            return (row.get(col) or "").strip() if col else ""

        warnings = (
            []
            if column["id"]
            else [
                "no id column: cards are numbered by row, so reordering rows changes ids"
            ]
        )
        default_board = options.get("board") or path.stem
        boards: dict[str, dict[str, Any]] = {}
        people: dict[str, dict[str, Any]] = {}
        for n, row in enumerate(rows, start=1):
            title = cell(row, "title")
            if not title:
                continue
            board_name = cell(row, "board") or default_board
            board = boards.setdefault(
                board_name,
                {
                    "id": slugify(board_name),
                    "name": board_name,
                    "lists": {},
                    "labels": {},
                    "cards": [],
                    "people": set(),
                },
            )
            list_name = cell(row, "list") or (
                "Done" if cell(row, "done").lower() in TRUE else "To do"
            )
            board["lists"].setdefault(
                list_name, {"id": slugify(list_name), "name": list_name}
            )
            card: dict[str, Any] = {
                "id": f"{board['id']}/{cell(row, 'id') or f'row-{n}'}",
                "name": title,
                "list": slugify(list_name),
            }
            if cell(row, "id"):
                card["ref"] = cell(row, "id")
            if cell(row, "description"):
                card["description"] = cell(row, "description")
            for fieldname, prop in (("due", "due"), ("created", "created_at")):
                if cell(row, fieldname):
                    when = iso_time(cell(row, fieldname))
                    if when is None:
                        warnings.append(
                            f"row {n + 1}: {fieldname} {cell(row, fieldname)!r} is not a date I can read; left out"
                        )
                    else:
                        card[prop] = when
            if cell(row, "done"):
                card["due_done"] = cell(row, "done").lower() in TRUE
            if cell(row, "url"):
                card["url"] = cell(row, "url")
            labels = [
                x.strip()
                for x in cell(row, "labels").replace(";", ",").split(",")
                if x.strip()
            ]
            for name in labels:
                board["labels"].setdefault(name, {"id": slugify(name), "name": name})
            if labels:
                card["labels"] = [slugify(x) for x in labels]
            names = [
                x.strip()
                for x in cell(row, "people").replace(";", ",").split(",")
                if x.strip()
            ]
            for name in names:
                people.setdefault(slugify(name), {"id": slugify(name), "name": name})
                board["people"].add(slugify(name))
            if names:
                card["people"] = [slugify(x) for x in names]
            board["cards"].append(card)
        return {
            "format": "tix/1",
            "source": self.source(
                options.get("key") or f"csv-{slugify(path.stem)}", "csv", path.name
            )
            | ({"x": {"warnings": warnings}} if warnings else {}),
            "complete": True,
            "people": list(people.values()),
            "boards": [
                {
                    "id": b["id"],
                    "name": b["name"],
                    "lists": list(b["lists"].values()),
                    "labels": list(b["labels"].values()),
                    "cards": b["cards"],
                    "people": sorted(b["people"]),
                }
                for b in boards.values()
            ],
        }
