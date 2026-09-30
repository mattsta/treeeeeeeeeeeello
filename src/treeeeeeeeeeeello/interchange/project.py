"""Project TIX ledger records into the current-state tables (the TIX counterpart of
normalize.py, which does the same for Trello JSON). A TIX record is marked with
"$tix": 1 and already uses namespaced ids (see importer.records); it is stored
in the ledger as is, so `rebuild` reproduces everything from it."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

Raw = dict[str, Any]

# How TIX event types are stored: the activity vocabulary reports and panels read
# (report.ACTIVITY_KIND_SQL classifies by type and these data paths).
EVENT_TYPES = {
    "created": "createCard",
    "moved": "updateCard",
    "edited": "updateCard",
    "archived": "updateCard",
    "unarchived": "updateCard",
    "commented": "commentCard",
    "checked": "updateCheckItemStateOnCard",
    "other": "other",
}


def is_tix(raw: Raw) -> bool:
    return raw.get("$tix") == 1


def _j(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _upsert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    cols = list(row)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        f" ON CONFLICT(id) DO UPDATE SET {updates}",
        [row[c] for c in cols],
    )


def _deleted(conn: sqlite3.Connection, table: str, object_id: str) -> None:
    conn.execute(f"UPDATE {table} SET deleted = 1 WHERE id = ?", (object_id,))


def workspace(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    _upsert(
        conn,
        "workspaces",
        {
            "id": raw["id"],
            "name": raw.get("name"),
            "display_name": raw.get("name"),
            "url": raw.get("url"),
            "raw": _j(raw),
        },
    )


def member(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    _upsert(
        conn,
        "members",
        {
            "id": raw["id"],
            "username": raw.get("handle") or raw.get("name"),
            "full_name": raw.get("name"),
            "raw": _j(raw),
        },
    )


def board(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    if deleted:
        return _deleted(conn, "boards", raw["id"])
    _upsert(
        conn,
        "boards",
        {
            "id": raw["id"],
            "workspace_id": raw.get("workspace"),
            "name": raw.get("name") or "",
            "description": raw.get("description"),
            "closed": int(bool(raw.get("closed"))),
            "url": raw.get("url"),
            "short_link": raw.get("ref"),
            "date_last_activity": raw.get("updated_at"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )
    conn.execute("DELETE FROM board_members WHERE board_id = ?", (raw["id"],))
    conn.executemany(
        "INSERT OR IGNORE INTO board_members (board_id, member_id, member_type) VALUES (?, ?, 'normal')",
        [(raw["id"], p) for p in raw.get("people") or []],
    )


def label(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    if deleted:
        return _deleted(conn, "labels", raw["id"])
    _upsert(
        conn,
        "labels",
        {
            "id": raw["id"],
            "board_id": raw.get("board"),
            "name": raw.get("name"),
            "color": raw.get("color"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )


def custom_field(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    if deleted:
        return _deleted(conn, "custom_fields", raw["id"])
    _upsert(
        conn,
        "custom_fields",
        {
            "id": raw["id"],
            "board_id": raw.get("board"),
            "name": raw.get("name"),
            "type": raw.get("type"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )


def list_(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    if deleted:
        return _deleted(conn, "lists", raw["id"])
    _upsert(
        conn,
        "lists",
        {
            "id": raw["id"],
            "board_id": raw["board"],
            "name": raw.get("name") or "",
            "closed": int(bool(raw.get("closed"))),
            "pos": raw.get("position"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )


def card(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    card_id = raw["id"]
    if deleted:
        return _deleted(conn, "cards", card_id)
    _upsert(
        conn,
        "cards",
        {
            "id": card_id,
            "board_id": raw["board"],
            "list_id": raw.get("list"),
            "name": raw.get("name") or "",
            "description": raw.get("description"),
            "closed": int(bool(raw.get("closed"))),
            "pos": raw.get("position"),
            "due": raw.get("due"),
            "due_complete": int(bool(raw.get("due_done"))),
            "start": raw.get("start"),
            "url": raw.get("url"),
            "short_link": raw.get("ref"),
            "id_short": None,
            "date_last_activity": raw.get("updated_at") or raw.get("created_at"),
            "created_at": raw.get("created_at"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )
    conn.execute("DELETE FROM card_labels WHERE card_id = ?", (card_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO card_labels (card_id, label_id) VALUES (?, ?)",
        [(card_id, x) for x in raw.get("labels") or []],
    )
    conn.execute("DELETE FROM card_members WHERE card_id = ?", (card_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO card_members (card_id, member_id) VALUES (?, ?)",
        [(card_id, x) for x in raw.get("people") or []],
    )
    conn.execute("DELETE FROM custom_field_items WHERE card_id = ?", (card_id,))
    for field_id, value in (raw.get("fields") or {}).items():
        _upsert(
            conn,
            "custom_field_items",
            {
                "id": f"{card_id}.{field_id}",
                "card_id": card_id,
                "custom_field_id": field_id,
                "value_text": None if value is None else str(value),
                "option_id": None,
                "raw": _j({"field": field_id, "value": value}),
            },
        )
    attachments = raw.get("attachments") or []
    for att in attachments:
        _upsert(
            conn,
            "attachments",
            {
                "id": att["id"],
                "card_id": card_id,
                "name": att.get("name"),
                "url": att.get("url"),
                "mime_type": att.get("mime_type"),
                "bytes": att.get("bytes"),
                "is_upload": int(bool(att.get("file"))),
                "date": att.get("at"),
                "raw": _j(att),
            },
        )
    keep = [att["id"] for att in attachments]
    conn.execute(
        f"DELETE FROM attachments WHERE card_id = ? AND id NOT IN ({', '.join('?' for _ in keep)})",
        [card_id, *keep],
    )


def checklist(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    checklist_id = raw["id"]
    if deleted:
        _deleted(conn, "checklists", checklist_id)
        conn.execute("DELETE FROM check_items WHERE checklist_id = ?", (checklist_id,))
        return
    _upsert(
        conn,
        "checklists",
        {
            "id": checklist_id,
            "board_id": raw.get("board"),
            "card_id": raw.get("card"),
            "name": raw.get("name"),
            "pos": raw.get("position"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )
    conn.execute("DELETE FROM check_items WHERE checklist_id = ?", (checklist_id,))
    for item in raw.get("items") or []:
        _upsert(
            conn,
            "check_items",
            {
                "id": item["id"],
                "checklist_id": checklist_id,
                "card_id": raw.get("card"),
                "name": item.get("name"),
                "state": "complete" if item.get("done") else "incomplete",
                "pos": item.get("position"),
                "due": item.get("due"),
                "member_id": item.get("person"),
                "raw": _j(item),
            },
        )


def action(conn: sqlite3.Connection, raw: Raw, deleted: bool) -> None:
    _upsert(
        conn,
        "actions",
        {
            "id": raw["id"],
            "board_id": raw.get("board"),
            "card_id": raw.get("card"),
            "list_id": raw.get("list"),
            "type": raw.get("type") or "other",
            "date": raw.get("date") or "",
            "member_id": raw.get("person"),
            "text": raw.get("text"),
            "raw": _j(raw),
        },
    )


APPLY: dict[str, Callable[[sqlite3.Connection, Raw, bool], None]] = {
    "workspace": workspace,
    "member": member,
    "board": board,
    "label": label,
    "custom_field": custom_field,
    "list": list_,
    "card": card,
    "checklist": checklist,
    "action": action,
}
