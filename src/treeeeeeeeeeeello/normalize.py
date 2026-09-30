"""Project raw Trello objects into the current-state tables.

This is the only place that knows how Trello JSON maps to columns (records from
other sources arrive as TIX and are projected by interchange.project; `apply`
chooses). Because the
ledger keeps every raw version, changing this mapping is safe: edit it, then
run `treeeeeeeeeeeello rebuild` to regenerate every current-state table.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

KINDS = (
    "workspace",
    "member",
    "board",
    "label",
    "custom_field",
    "list",
    "card",
    "checklist",
    "action",
)

# Fields that change on every view rather than on real edits; excluded from
# content hashing so they don't create spurious versions.
VOLATILE_FIELDS = {"dateLastView", "dateLastViewed"}

Row = dict[str, Any]


def created_at_from_id(trello_id: str) -> str | None:
    """Trello ids are Mongo ObjectIds: the first 8 hex chars are a Unix timestamp."""
    try:
        seconds = int(trello_id[:8], 16)
    except ValueError, TypeError:
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def _canonical(value: Any) -> Any:
    """Trello returns id arrays (idBoards, idLabels, ...) in unstable order; they
    are sets semantically, so lists made only of strings are sorted."""
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        if value and all(isinstance(v, str) for v in value):
            return sorted(value)
        return [_canonical(v) for v in value]
    return value


def hashable(raw: dict[str, Any]) -> dict[str, Any]:
    """The view of an object used for change detection."""
    return _canonical({k: v for k, v in raw.items() if k not in VOLATILE_FIELDS})


def _j(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _upsert(conn: sqlite3.Connection, table: str, row: Row) -> None:
    cols = list(row)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        [row[c] for c in cols],
    )


def _mark_deleted(conn: sqlite3.Connection, table: str, object_id: str) -> None:
    conn.execute(f"UPDATE {table} SET deleted = 1 WHERE id = ?", (object_id,))


# --- per-kind projections ----------------------------------------------------


def apply_workspace(
    conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool
) -> None:
    _upsert(
        conn,
        "workspaces",
        {
            "id": raw["id"],
            "name": raw.get("name"),
            "display_name": raw.get("displayName"),
            "url": raw.get("url"),
            "raw": _j(raw),
        },
    )


def apply_member(conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool) -> None:
    _upsert(
        conn,
        "members",
        {
            "id": raw["id"],
            "username": raw.get("username"),
            "full_name": raw.get("fullName"),
            "raw": _j(raw),
        },
    )


def apply_board(conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool) -> None:
    if deleted:
        _mark_deleted(conn, "boards", raw["id"])
        return
    _upsert(
        conn,
        "boards",
        {
            "id": raw["id"],
            "workspace_id": raw.get("idOrganization"),
            "name": raw.get("name") or "",
            "description": raw.get("desc"),
            "closed": int(bool(raw.get("closed"))),
            "url": raw.get("url"),
            "short_link": raw.get("shortLink"),
            "date_last_activity": raw.get("dateLastActivity"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )
    conn.execute("DELETE FROM board_members WHERE board_id = ?", (raw["id"],))
    conn.executemany(
        "INSERT OR IGNORE INTO board_members (board_id, member_id, member_type) VALUES (?, ?, ?)",
        [
            (raw["id"], m["idMember"], m.get("memberType"))
            for m in raw.get("memberships") or []
        ],
    )


def apply_label(conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool) -> None:
    if deleted:
        _mark_deleted(conn, "labels", raw["id"])
        return
    _upsert(
        conn,
        "labels",
        {
            "id": raw["id"],
            "board_id": raw.get("idBoard"),
            "name": raw.get("name"),
            "color": raw.get("color"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )


def apply_custom_field(
    conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool
) -> None:
    if deleted:
        _mark_deleted(conn, "custom_fields", raw["id"])
        return
    _upsert(
        conn,
        "custom_fields",
        {
            "id": raw["id"],
            "board_id": raw.get("idModel"),
            "name": raw.get("name"),
            "type": raw.get("type"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )


def apply_list(conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool) -> None:
    if deleted:
        _mark_deleted(conn, "lists", raw["id"])
        return
    _upsert(
        conn,
        "lists",
        {
            "id": raw["id"],
            "board_id": raw["idBoard"],
            "name": raw.get("name") or "",
            "closed": int(bool(raw.get("closed"))),
            "pos": raw.get("pos"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )


def _custom_value(item: dict[str, Any]) -> str | None:
    value = item.get("value") or {}
    for key in ("text", "number", "date", "checked"):
        if key in value:
            return str(value[key])
    return None


def apply_card(conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool) -> None:
    card_id = raw["id"]
    if deleted:
        _mark_deleted(conn, "cards", card_id)
        return
    _upsert(
        conn,
        "cards",
        {
            "id": card_id,
            "board_id": raw["idBoard"],
            "list_id": raw.get("idList"),
            "name": raw.get("name") or "",
            "description": raw.get("desc"),
            "closed": int(bool(raw.get("closed"))),
            "pos": raw.get("pos"),
            "due": raw.get("due"),
            "due_complete": int(bool(raw.get("dueComplete"))),
            "start": raw.get("start"),
            "url": raw.get("url"),
            "short_link": raw.get("shortLink"),
            "id_short": raw.get("idShort"),
            "date_last_activity": raw.get("dateLastActivity"),
            "created_at": created_at_from_id(card_id),
            "deleted": 0,
            "raw": _j(raw),
        },
    )

    conn.execute("DELETE FROM card_labels WHERE card_id = ?", (card_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO card_labels (card_id, label_id) VALUES (?, ?)",
        [(card_id, label_id) for label_id in raw.get("idLabels") or []],
    )
    conn.execute("DELETE FROM card_members WHERE card_id = ?", (card_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO card_members (card_id, member_id) VALUES (?, ?)",
        [(card_id, member_id) for member_id in raw.get("idMembers") or []],
    )

    conn.execute("DELETE FROM custom_field_items WHERE card_id = ?", (card_id,))
    for item in raw.get("customFieldItems") or []:
        _upsert(
            conn,
            "custom_field_items",
            {
                "id": item["id"],
                "card_id": card_id,
                "custom_field_id": item.get("idCustomField"),
                "value_text": _custom_value(item),
                "option_id": item.get("idValue"),
                "raw": _j(item),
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
                "mime_type": att.get("mimeType"),
                "bytes": att.get("bytes"),
                "is_upload": int(bool(att.get("isUpload"))),
                "date": att.get("date"),
                "raw": _j(att),
            },
        )
    current = [att["id"] for att in attachments]
    conn.execute(
        f"DELETE FROM attachments WHERE card_id = ? AND id NOT IN ({', '.join('?' for _ in current)})",
        [card_id, *current],
    )


def apply_checklist(
    conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool
) -> None:
    checklist_id = raw["id"]
    if deleted:
        _mark_deleted(conn, "checklists", checklist_id)
        conn.execute("DELETE FROM check_items WHERE checklist_id = ?", (checklist_id,))
        return
    _upsert(
        conn,
        "checklists",
        {
            "id": checklist_id,
            "board_id": raw.get("idBoard"),
            "card_id": raw.get("idCard"),
            "name": raw.get("name"),
            "pos": raw.get("pos"),
            "deleted": 0,
            "raw": _j(raw),
        },
    )
    conn.execute("DELETE FROM check_items WHERE checklist_id = ?", (checklist_id,))
    for item in raw.get("checkItems") or []:
        _upsert(
            conn,
            "check_items",
            {
                "id": item["id"],
                "checklist_id": checklist_id,
                "card_id": raw.get("idCard"),
                "name": item.get("name"),
                "state": item.get("state"),
                "pos": item.get("pos"),
                "due": item.get("due"),
                "member_id": item.get("idMember"),
                "raw": _j(item),
            },
        )


def apply_action(conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool) -> None:
    data = raw.get("data") or {}
    creator = raw.get("memberCreator")
    if creator and creator.get("id"):
        conn.execute(
            "INSERT OR IGNORE INTO members (id, username, full_name, raw) VALUES (?, ?, ?, ?)",
            (
                creator["id"],
                creator.get("username"),
                creator.get("fullName"),
                _j(creator),
            ),
        )
    _upsert(
        conn,
        "actions",
        {
            "id": raw["id"],
            "board_id": (data.get("board") or {}).get("id"),
            "card_id": (data.get("card") or {}).get("id"),
            "list_id": (data.get("list") or {}).get("id"),
            "type": raw.get("type") or "",
            "date": raw.get("date") or "",
            "member_id": raw.get("idMemberCreator"),
            "text": data.get("text"),
            "raw": _j(raw),
        },
    )


APPLY: dict[str, Callable[[sqlite3.Connection, dict[str, Any], bool], None]] = {
    "workspace": apply_workspace,
    "member": apply_member,
    "board": apply_board,
    "label": apply_label,
    "custom_field": apply_custom_field,
    "list": apply_list,
    "card": apply_card,
    "checklist": apply_checklist,
    "action": apply_action,
}

CURRENT_STATE_TABLES = (
    "workspaces",
    "boards",
    "lists",
    "cards",
    "labels",
    "card_labels",
    "members",
    "board_members",
    "card_members",
    "checklists",
    "check_items",
    "custom_fields",
    "custom_field_items",
    "attachments",
    "actions",
)


def apply(
    kind: str, conn: sqlite3.Connection, raw: dict[str, Any], deleted: bool
) -> None:
    """Project one ledger record: Trello JSON here, TIX records (marked "$tix": 1,
    from any other source) by interchange.project. Both fill the same tables."""
    if raw.get("$tix") == 1:
        from .interchange.project import APPLY as TIX_APPLY

        TIX_APPLY[kind](conn, raw, deleted)
    else:
        APPLY[kind](conn, raw, deleted)
