"""Markdown task lists: a .md file, or a folder of them (Obsidian vaults, READMEs,
plain notes).

    # Board name              (a file without one: the file name)
    ## List name              (cards before any ## go in "Tasks")
    - [ ] Card title  #label @person  ^card-id
      Indented text becomes the card's description.
      - [x] indented tasks become checklist items

- [x] cards stay where they are, with a green "done" label (not hidden).
- Ids: an Obsidian block id (^card-id) or {#card-id} at the end of the line keeps a
  card's id stable when you edit its text. Without one, the id comes from the list
  and the title, so renaming a card imports it as a new card (and, with complete,
  removes the old one).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, ClassVar

from . import Adapter, AdapterError, slugify

TASK = re.compile(r"^(?P<indent>\s*)[-*+] \[(?P<mark>[ xX])\] (?P<text>.*)$")
EXPLICIT_ID = re.compile(
    r"\s*(?:\^(?P<caret>[A-Za-z0-9-]+)|\{#(?P<brace>[A-Za-z0-9_-]+)\})\s*$"
)
TAG = re.compile(r"(?<!\S)#([\w/-]+)")
PERSON = re.compile(r"(?<!\S)@([\w.-]+)")


class MarkdownTasks(Adapter):
    name = "markdown"
    system = "markdown"
    description = "Markdown task lists: # board, ## list, - [ ] card (a file or a folder of .md files)"
    input_help = "a .md file or a folder"
    options: ClassVar[dict[str, str]] = {
        "key": "source key (default: md-<file or folder name>)"
    }

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        self.check_options(options, self.options)
        files = sorted(path.rglob("*.md")) if path.is_dir() else [path]
        if not files:
            raise AdapterError(f"no .md files in {path}")
        boards: dict[str, dict[str, Any]] = {}
        people: dict[str, dict[str, Any]] = {}
        for file in files:
            self._file(file, path, boards, people)
        return {
            "format": "tix/1",
            "source": self.source(
                options.get("key") or f"md-{slugify(path.stem)}", "markdown", path.name
            ),
            "complete": True,
            "people": list(people.values()),
            "boards": [
                b
                | {
                    "lists": list(b["lists"].values()),
                    "labels": list(b["labels"].values()),
                    "people": sorted(b["people"]),
                }
                for b in boards.values()
                if b["cards"]
            ],
        }

    def _file(self, file: Path, root: Path, boards: dict, people: dict) -> None:
        board = list_ = card = None
        relative = file.relative_to(root) if root.is_dir() else Path(file.name)

        def open_board(name: str) -> dict[str, Any]:
            bid = slugify(str(relative.with_suffix(""))) + (
                "/" + slugify(name) if name != file.stem else ""
            )
            return boards.setdefault(
                bid,
                {
                    "id": bid,
                    "name": name,
                    "lists": {},
                    "labels": {},
                    "cards": [],
                    "people": set(),
                },
            )

        for line in file.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                board, list_, card = open_board(line[2:].strip()), None, None
                continue
            if line.startswith("## "):
                board = board or open_board(file.stem)
                name = line[3:].strip()
                list_ = board["lists"].setdefault(
                    slugify(name), {"id": slugify(name), "name": name}
                )
                card = None
                continue
            task = TASK.match(line)
            if task and not task["indent"]:
                board = board or open_board(file.stem)
                list_ = list_ or board["lists"].setdefault(
                    "tasks", {"id": "tasks", "name": "Tasks"}
                )
                text = task["text"]
                explicit = EXPLICIT_ID.search(text)
                if explicit:
                    text = text[: explicit.start()]
                labels = TAG.findall(text)
                names = PERSON.findall(text)
                title = PERSON.sub("", TAG.sub("", text)).strip() or text.strip()
                cid = explicit and (explicit["caret"] or explicit["brace"])
                card = {
                    "id": f"{board['id']}/{cid or list_['id'] + '/' + slugify(title)}",
                    "name": title,
                    "list": list_["id"],
                }
                if task["mark"] in "xX":
                    labels.append("done")
                for label in labels:
                    board["labels"].setdefault(
                        slugify(label),
                        {
                            "id": slugify(label),
                            "name": label,
                            "color": "green" if label == "done" else None,
                        },
                    )
                if labels:
                    card["labels"] = [slugify(x) for x in dict.fromkeys(labels)]
                for name in names:
                    people.setdefault(
                        slugify(name),
                        {"id": slugify(name), "name": name, "handle": name},
                    )
                    board["people"].add(slugify(name))
                if names:
                    card["people"] = [slugify(x) for x in names]
                if any(c["id"] == card["id"] for c in board["cards"]):
                    card["id"] += (
                        f"~{sum(1 for c in board['cards'] if c['id'].startswith(card['id']))}"
                    )
                board["cards"].append(card)
            elif task and card is not None:
                checklist = (
                    card.setdefault(
                        "checklists", [{"id": "tasks", "name": "Tasks", "items": []}]
                    )
                )[0]
                checklist["items"].append(
                    {
                        "id": f"i{len(checklist['items']) + 1}",
                        "name": task["text"].strip(),
                        "done": task["mark"] in "xX",
                    }
                )
            elif card is not None and line.startswith(("  ", "\t")) and line.strip():
                card["description"] = (
                    card.get("description", "") + "\n" + line.strip()
                ).strip()
            elif not line.strip():
                continue
            else:
                card = None  # prose between cards ends the current card
