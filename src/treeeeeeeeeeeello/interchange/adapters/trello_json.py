"""Trello board export: the JSON from a board's menu (Print, export and share →
Export as JSON). For boards in accounts this app doesn't sync.

A board also synced through the API would appear twice (the export's ids are
namespaced by the source key), so use this for boards you don't sync.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

from ...normalize import created_at_from_id
from . import Adapter, AdapterError


class TrelloExport(Adapter):
    name = "trello-json"
    system = "trello"
    description = (
        "Trello board export JSON (board menu → Print, export and share → JSON)"
    )
    input_help = "a board .json export"
    options: ClassVar[dict[str, str]] = {"key": "source key (default: trello-export)"}

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        self.check_options(options, self.options)
        board = json.loads(path.read_text())
        if not isinstance(board, dict) or "lists" not in board or "cards" not in board:
            raise AdapterError(
                "expected a Trello board export (an object with lists and cards)"
            )
        members = {m["id"]: m for m in board.get("members") or []}
        people = [
            {
                "id": m["id"],
                "name": m.get("fullName") or m.get("username") or m["id"],
                **({"handle": m["username"]} if m.get("username") else {}),
            }
            for m in members.values()
        ]
        label_ids = {lab["id"] for lab in board.get("labels") or []}
        list_ids = {lst["id"] for lst in board.get("lists") or []}
        field_ids = {f["id"] for f in board.get("customFields") or []}
        checklists: dict[str, list[dict[str, Any]]] = {}
        for cl in board.get("checklists") or []:
            checklists.setdefault(cl["idCard"], []).append(
                {
                    "id": cl["id"],
                    "name": cl.get("name") or "",
                    "position": cl.get("pos") or 0,
                    "items": [
                        {
                            "id": it["id"],
                            "name": it.get("name") or "",
                            "done": it.get("state") == "complete",
                            "position": it.get("pos") or 0,
                            **({"due": it["due"]} if it.get("due") else {}),
                            **(
                                {"person": it["idMember"]}
                                if it.get("idMember") in members
                                else {}
                            ),
                        }
                        for it in sorted(
                            cl.get("checkItems") or [], key=lambda i: i.get("pos") or 0
                        )
                    ],
                }
            )
        comments: dict[str, list[dict[str, Any]]] = {}
        events = []
        card_ids = {c["id"] for c in board["cards"]}
        for action in board.get("actions") or []:
            data = action.get("data") or {}
            card_id = (data.get("card") or {}).get("id")
            author = action.get("idMemberCreator")
            base = {
                "id": action["id"],
                "at": action.get("date"),
                **({"person": author} if author in members else {}),
            }
            if not base["at"]:
                continue
            if action.get("type") == "commentCard" and card_id in card_ids:
                comments.setdefault(card_id, []).append(
                    {
                        "id": action["id"],
                        "text": data.get("text") or "",
                        "at": action["date"],
                        **({"author": author} if author in members else {}),
                    }
                )
                continue
            event: dict[str, Any] | None = None
            if action.get("type") == "createCard":
                event = base | {"type": "created"}
            elif action.get("type") == "updateCard" and (
                data.get("listAfter") or {}
            ).get("id"):
                event = base | {
                    "type": "moved",
                    "list": data["listAfter"]["id"],
                    "from_list": (data.get("listBefore") or {}).get("id"),
                }
            elif action.get("type") == "updateCard" and "closed" in (
                data.get("old") or {}
            ):
                event = base | {
                    "type": "unarchived" if data["old"]["closed"] else "archived"
                }
            elif action.get("type") == "updateCard":
                event = base | {"type": "edited"}
            elif action.get("type") == "updateCheckItemStateOnCard":
                event = base | {"type": "checked"}
            if event is not None:
                if card_id in card_ids:
                    event["card"] = card_id
                for prop in ("list", "from_list"):
                    if event.get(prop) not in list_ids:
                        event.pop(prop, None)
                events.append(event)
        cards = []
        for c in sorted(board["cards"], key=lambda c: c.get("pos") or 0):
            card: dict[str, Any] = {
                "id": c["id"],
                "name": c.get("name") or "",
                "position": c.get("pos") or 0,
                "closed": bool(c.get("closed")),
                "due_done": bool(c.get("dueComplete")),
                "labels": [x for x in c.get("idLabels") or [] if x in label_ids],
                "people": [x for x in c.get("idMembers") or [] if x in members],
                "created_at": created_at_from_id(c["id"]),
            }
            for src, prop in (
                ("idList", "list"),
                ("desc", "description"),
                ("due", "due"),
                ("start", "start"),
                ("url", "url"),
                ("shortLink", "ref"),
                ("dateLastActivity", "updated_at"),
            ):
                if c.get(src) and (src != "idList" or c[src] in list_ids):
                    card[prop] = c[src]
            fields = {
                i["idCustomField"]: next(iter((i.get("value") or {}).values()), None)
                for i in c.get("customFieldItems") or []
                if i.get("idCustomField") in field_ids
            }
            if fields:
                card["fields"] = fields
            if c["id"] in checklists:
                card["checklists"] = checklists[c["id"]]
            if c["id"] in comments:
                card["comments"] = comments[c["id"]]
            attachments = [
                {
                    "id": a["id"],
                    "name": a.get("name") or "attachment",
                    "url": a.get("url"),
                    **({"mime_type": a["mimeType"]} if a.get("mimeType") else {}),
                    **(
                        {"bytes": a["bytes"]} if isinstance(a.get("bytes"), int) else {}
                    ),
                    **({"at": a["date"]} if a.get("date") else {}),
                }
                for a in c.get("attachments") or []
            ]
            if attachments:
                card["attachments"] = attachments
            cards.append(card)
        field_types = {
            "text": "text",
            "number": "number",
            "date": "date",
            "checkbox": "checkbox",
            "list": "list",
        }
        out_board = {
            "id": board["id"],
            "name": board.get("name") or "board",
            "description": board.get("desc") or None,
            "url": board.get("url"),
            "closed": bool(board.get("closed")),
            "updated_at": board.get("dateLastActivity"),
            "people": list(members),
            "labels": [
                {
                    "id": lab["id"],
                    "name": lab.get("name") or None,
                    "color": lab.get("color"),
                }
                for lab in board.get("labels") or []
            ],
            "fields": [
                {
                    "id": f["id"],
                    "name": f.get("name") or f["id"],
                    "type": field_types.get(f.get("type"), "text"),
                }
                for f in board.get("customFields") or []
            ],
            "lists": [
                {
                    "id": lst["id"],
                    "name": lst.get("name") or "",
                    "position": lst.get("pos") or 0,
                    "closed": bool(lst.get("closed")),
                }
                for lst in board.get("lists") or []
            ],
            "cards": cards,
            "events": events,
        }
        return {
            "format": "tix/1",
            "source": self.source(
                options.get("key") or "trello-export", "trello", "Trello export"
            ),
            "complete": True,
            "people": people,
            "boards": [{k: v for k, v in out_board.items() if v is not None}],
        }
