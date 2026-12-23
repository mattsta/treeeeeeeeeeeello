"""Export boards from the store (any source: Trello or imported) as a TIX document.
Reads the current-state tables, with local edits applied by default (what the app
shows), so an export → import round trip reproduces boards, lists, cards, labels,
fields, checklists, comments, attachments and activity."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..store import utcnow
from .validate import FORMAT


def _rows(conn: sqlite3.Connection, sql: str, params: list[Any]) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()


def _in(ids: list[str]) -> str:
    return ", ".join("?" for _ in ids) or "NULL"


def _event(row: sqlite3.Row) -> dict[str, Any] | None:
    """A stored action as a TIX event (None: comments, exported with their card)."""
    data = (json.loads(row["raw"]) or {}).get("data") or {}
    kind = row["type"]
    event: dict[str, Any] = {"id": row["id"], "at": row["date"]}
    if kind == "commentCard":
        return None
    if kind in ("createCard", "copyCard", "convertToCardFromCheckItem"):
        event["type"] = "created"
    elif kind == "updateCard" and (data.get("listAfter") or {}).get("id"):
        event |= {
            "type": "moved",
            "list": data["listAfter"]["id"],
            "from_list": (data.get("listBefore") or {}).get("id"),
        }
    elif kind == "updateCard" and "closed" in (data.get("old") or {}):
        event["type"] = "unarchived" if data["old"]["closed"] else "archived"
    elif kind == "updateCard":
        event["type"] = "edited"
    elif kind == "updateCheckItemStateOnCard":
        event["type"] = "checked"
    else:
        event |= {"type": "other", "text": kind}
    if row["card_id"]:
        event["card"] = row["card_id"]
    if row["member_id"]:
        event["person"] = row["member_id"]
    return {k: v for k, v in event.items() if v is not None}


def export(
    conn: sqlite3.Connection,
    board_ids: list[str],
    key: str = "export",
    system: str = "treeeeeeeeeeeello",
    local_edits: bool = True,
    files_dir: Path | None = None,
    progress: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """A TIX document for these boards. With `files_dir`, stored attachment files
    are copied there and referenced by relative `file` paths."""
    cards_table = (
        "eff_cards"
        if local_edits
        else "(SELECT *, 0 AS local_modified FROM cards WHERE deleted = 0)"
    )
    items_table = "eff_check_items" if local_edits else "check_items"
    people: set[str] = set()
    workspaces: set[str] = set()
    boards_out = []
    rows = _rows(
        conn,
        f"SELECT * FROM boards WHERE id IN ({_in(board_ids)}) AND deleted = 0",
        board_ids,
    )
    for done, board in enumerate(rows):
        bid = board["id"]
        if progress:
            progress(f"exporting {board['name']}", done, len(rows))
        if board["workspace_id"]:
            workspaces.add(board["workspace_id"])
        members = [
            r[0]
            for r in _rows(
                conn, "SELECT member_id FROM board_members WHERE board_id = ?", [bid]
            )
        ]
        people.update(members)
        labels = [
            {"id": r["id"], "name": r["name"], "color": r["color"]}
            for r in _rows(
                conn, "SELECT * FROM labels WHERE board_id = ? AND deleted = 0", [bid]
            )
        ]
        label_ids = {lab["id"] for lab in labels}
        fields = [
            {
                "id": r["id"],
                "name": r["name"] or r["id"],
                "type": r["type"]
                if r["type"] in ("text", "number", "date", "checkbox", "list")
                else "text",
            }
            for r in _rows(
                conn,
                "SELECT * FROM custom_fields WHERE board_id = ? AND deleted = 0",
                [bid],
            )
        ]
        lists = [
            {
                "id": r["id"],
                "name": r["name"],
                "position": r["pos"] or 0.0,
                "closed": bool(r["closed"]),
            }
            for r in _rows(
                conn,
                "SELECT * FROM lists WHERE board_id = ? AND deleted = 0 ORDER BY pos",
                [bid],
            )
        ]
        list_ids = {lst["id"] for lst in lists}
        cards = []
        for c in _rows(
            conn,
            f"SELECT e.*, c.created_at FROM {cards_table} e LEFT JOIN cards c ON c.id = e.id"
            f" WHERE e.board_id = ? ORDER BY e.pos",
            [bid],
        ):
            cid = c["id"]
            card: dict[str, Any] = {
                "id": cid,
                "name": c["name"] or "",
                "position": c["pos"] or 0.0,
                "closed": bool(c["closed"]),
                "due_done": bool(c["due_complete"]),
            }
            if c["list_id"] in list_ids:
                card["list"] = c["list_id"]
            for column, prop in (
                ("description", "description"),
                ("due", "due"),
                ("url", "url"),
                ("short_link", "ref"),
                ("created_at", "created_at"),
                ("date_last_activity", "updated_at"),
            ):
                if c[column]:
                    card[prop] = c[column]
            card["labels"] = [
                r[0]
                for r in _rows(
                    conn, "SELECT label_id FROM card_labels WHERE card_id = ?", [cid]
                )
                if r[0] in label_ids
            ]
            card["people"] = [
                r[0]
                for r in _rows(
                    conn, "SELECT member_id FROM card_members WHERE card_id = ?", [cid]
                )
            ]
            people.update(card["people"])
            values = {
                r["custom_field_id"]: r["value_text"]
                for r in _rows(
                    conn,
                    "SELECT custom_field_id, value_text FROM custom_field_items WHERE card_id = ?",
                    [cid],
                )
                if r["custom_field_id"] in {f["id"] for f in fields}
            }
            if values:
                card["fields"] = values
            checklists = []
            for cl in _rows(
                conn,
                "SELECT * FROM checklists WHERE card_id = ? AND deleted = 0 ORDER BY pos",
                [cid],
            ):
                items = []
                for it in _rows(
                    conn,
                    f"SELECT i.*, b.due, b.member_id FROM {items_table} i"
                    f" JOIN check_items b ON b.id = i.id WHERE i.checklist_id = ? ORDER BY i.pos",
                    [cl["id"]],
                ):
                    item = {
                        "id": it["id"],
                        "name": it["name"] or "",
                        "done": it["state"] == "complete",
                    }
                    if it["due"]:
                        item["due"] = it["due"]
                    if it["member_id"]:
                        item["person"] = it["member_id"]
                        people.add(it["member_id"])
                    items.append(item)
                checklists.append(
                    {"id": cl["id"], "name": cl["name"] or "", "items": items}
                )
            if checklists:
                card["checklists"] = checklists
            comments = []
            for cm in _rows(
                conn,
                "SELECT * FROM actions WHERE card_id = ? AND type = 'commentCard' ORDER BY date",
                [cid],
            ):
                comment = {"id": cm["id"], "text": cm["text"] or "", "at": cm["date"]}
                if cm["member_id"]:
                    comment["author"] = cm["member_id"]
                    people.add(cm["member_id"])
                comments.append(comment)
            if comments:
                card["comments"] = comments
            attachments = []
            for a in _rows(
                conn,
                "SELECT a.*, f.local_path FROM attachments a LEFT JOIN attachment_files f"
                " ON f.attachment_id = a.id WHERE a.card_id = ?",
                [cid],
            ):
                att: dict[str, Any] = {"id": a["id"], "name": a["name"] or "file"}
                for column, prop in (
                    ("url", "url"),
                    ("mime_type", "mime_type"),
                    ("bytes", "bytes"),
                    ("date", "at"),
                ):
                    if a[column] is not None:
                        att[prop] = a[column]
                if files_dir is not None and a["local_path"]:
                    source = _data_path(conn, a["local_path"])
                    if source is not None and source.is_file():
                        relative = Path("files") / Path(a["local_path"]).relative_to(
                            "attachments"
                        )
                        (files_dir / relative).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, files_dir / relative)
                        att["file"] = str(relative)
                attachments.append(att)
            if attachments:
                card["attachments"] = attachments
            cards.append(card)
        card_ids = {c["id"] for c in cards}
        events = []
        for row in _rows(
            conn, "SELECT * FROM actions WHERE board_id = ? ORDER BY date", [bid]
        ):
            event = _event(row)
            if event is None or not event.get("at"):
                continue
            if event.get("card") not in card_ids:
                event.pop("card", None)
            for prop in ("list", "from_list"):
                if event.get(prop) not in list_ids:
                    event.pop(prop, None)
            if event.get("person"):
                people.add(event["person"])
            events.append(event)
        board_out: dict[str, Any] = {
            "id": bid,
            "name": board["name"],
            "closed": bool(board["closed"]),
            "labels": labels,
            "fields": fields,
            "lists": lists,
            "cards": cards,
            "events": events,
            "people": members,
        }
        for column, prop in (
            ("workspace_id", "workspace"),
            ("description", "description"),
            ("url", "url"),
            ("date_last_activity", "updated_at"),
        ):
            if board[column]:
                board_out[prop] = board[column]
        boards_out.append(board_out)
    people_out = [
        {
            "id": r["id"],
            "name": r["full_name"] or r["username"] or r["id"],
            **({"handle": r["username"]} if r["username"] else {}),
        }
        for r in _rows(
            conn,
            f"SELECT * FROM members WHERE id IN ({_in(sorted(people))})",
            sorted(people),
        )
    ]
    known_people = {p["id"] for p in people_out}
    for b in boards_out:  # drop references to people the store never saw
        b["people"] = [p for p in b["people"] if p in known_people]
        for c in b["cards"]:
            c["people"] = [p for p in c["people"] if p in known_people]
            for cm in c.get("comments", []):
                if cm.get("author") not in known_people:
                    cm.pop("author", None)
            for cl in c.get("checklists", []):
                for it in cl["items"]:
                    if it.get("person") not in known_people:
                        it.pop("person", None)
        for e in b["events"]:
            if e.get("person") not in known_people:
                e.pop("person", None)
    ws_out = [
        {
            "id": r["id"],
            "name": r["display_name"] or r["name"] or r["id"],
            **({"url": r["url"]} if r["url"] else {}),
        }
        for r in _rows(
            conn,
            f"SELECT * FROM workspaces WHERE id IN ({_in(sorted(workspaces))})",
            sorted(workspaces),
        )
    ]
    known_ws = {w["id"] for w in ws_out}
    for b in boards_out:
        if b.get("workspace") not in known_ws:
            b.pop("workspace", None)
    return {
        "format": FORMAT,
        "source": {"key": key, "system": system, "exported_at": utcnow()},
        "complete": True,
        "people": people_out,
        "workspaces": ws_out,
        "boards": boards_out,
    }


def _data_path(conn: sqlite3.Connection, local_path: str) -> Path | None:
    """The data dir of this connection's store (attachments are stored relative to it)."""
    row = conn.execute("PRAGMA database_list").fetchone()
    return Path(row["file"]).parent / local_path if row and row["file"] else None
