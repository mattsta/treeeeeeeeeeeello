"""Read models for the web UI: effective (mirror + local) state shaped for templates."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import attachments, highlight, markdown, query, refs
from ..local import LocalLayer
from ..plugins import synthetic as plugin_synthetic
from . import runner

Record = dict[str, Any]


@dataclass(frozen=True)
class BoardFilters:
    q: str = ""
    label: str = ""
    member: str = ""
    status: str = "open"  # open | archived | all | local

    @property
    def active(self) -> bool:
        return bool(self.q or self.label or self.member or self.status != "open")

    def as_query(self) -> str:
        from urllib.parse import urlencode

        params = {k: v for k, v in vars(self).items() if v and not (k == "status" and v == "open")}
        return urlencode(params)


def workspaces_with_boards(conn: sqlite3.Connection) -> list[Record]:
    boards = query.rows(
        conn,
        "SELECT b.id, b.name, b.short_link, b.workspace_id, b.date_last_activity, s.last_fetched_at,"
        " (SELECT count(*) FROM eff_cards c WHERE c.board_id = b.id AND c.closed = 0) AS open_cards,"
        " (SELECT count(*) FROM local_patches p WHERE p.board_id = b.id) AS local_changes,"
        " json_extract(b.raw, '$.prefs.backgroundColor') AS bg,"
        " json_extract(b.raw, '$.prefs.backgroundBottomColor') AS bg2"
        " FROM boards b LEFT JOIN sync_state s ON s.board_id = b.id"
        " WHERE b.deleted = 0 AND b.closed = 0 ORDER BY b.date_last_activity DESC NULLS LAST",
    )
    workspaces = query.rows(conn, "SELECT id, name, display_name FROM workspaces ORDER BY display_name")
    by_ws: dict[str | None, list[Record]] = {}
    for board in boards:
        by_ws.setdefault(board["workspace_id"], []).append(board)
    out = [{**ws, "boards": by_ws.pop(ws["id"], [])} for ws in workspaces]
    return [ws for ws in out if ws["boards"]] + (
        [{"id": None, "display_name": "Other", "boards": sum(by_ws.values(), [])}] if by_ws else []
    )


def board_header(conn: sqlite3.Connection, board_id: str) -> Record:
    rows = query.rows(
        conn,
        "SELECT b.id, b.name, b.short_link, b.url, b.description, s.last_fetched_at,"
        " json_extract(b.raw, '$.prefs.backgroundColor') AS bg,"
        " json_extract(b.raw, '$.prefs.backgroundBottomColor') AS bg2"
        " FROM boards b LEFT JOIN sync_state s ON s.board_id = b.id WHERE b.id = ?",
        (board_id,),
    )
    if not rows:
        raise LookupError(f"no board {board_id!r}")
    board = rows[0]
    board["labels"] = query.rows(
        conn, "SELECT id, name, color FROM labels WHERE board_id = ? AND deleted = 0 ORDER BY name, color",
        (board_id,),
    )
    board["members"] = query.rows(
        conn,
        "SELECT m.id, m.username, m.full_name FROM board_members bm JOIN members m ON m.id = bm.member_id"
        " WHERE bm.board_id = ? ORDER BY m.username",
        (board_id,),
    )
    return board


def _card_tiles(conn: sqlite3.Connection, where: str, params: list[Any]) -> list[Record]:
    cards = query.rows(
        conn,
        "SELECT c.id, c.board_id, c.list_id, c.name, c.closed, c.pos, c.due, c.due_complete, c.short_link,"
        " c.local_modified, c.local_new, (c.description IS NOT NULL AND c.description != '') AS has_description,"
        " (SELECT count(*) FROM eff_check_items i WHERE i.card_id = c.id) AS check_total,"
        " (SELECT count(*) FROM eff_check_items i WHERE i.card_id = c.id AND i.state = 'complete') AS check_done,"
        " (SELECT count(*) FROM comments cm WHERE cm.card_id = c.id) AS comments,"
        " (SELECT count(*) FROM attachments a WHERE a.card_id = c.id) AS attachments,"
        " (SELECT count(*) FROM local_ops o WHERE o.op = 'note' AND o.target_id = c.id"
        "   AND o.id NOT IN (SELECT json_extract(r.payload, '$.op_id') FROM local_ops r WHERE r.op = 'revert'))"
        "   AS notes"
        f" FROM eff_cards c WHERE {where} ORDER BY c.pos",
        params,
    )
    if cards:
        ids = [c["id"] for c in cards]
        marks = ", ".join("?" for _ in ids)
        labels: dict[str, list[Record]] = {}
        for row in conn.execute(
            f"SELECT cl.card_id, l.name, l.color FROM card_labels cl JOIN labels l ON l.id = cl.label_id"
            f" WHERE cl.card_id IN ({marks}) AND l.deleted = 0",
            ids,
        ):
            labels.setdefault(row["card_id"], []).append({"name": row["name"], "color": row["color"]})
        for card in cards:
            card["labels"] = labels.get(card["id"], [])
    return cards


def synthetic_columns(conn: sqlite3.Connection, name: str) -> tuple[Record | None, list[Record]]:
    """Latest build of a synthetic workspace as columns of real card tiles,
    each carrying the placement's score and reason."""
    build = plugin_synthetic.latest_build(conn, name)
    if build is None:
        return None, []
    placed = plugin_synthetic.placements(conn, build["id"])
    ids = [p["card_id"] for p in placed]
    tiles = {t["id"]: t for t in _card_tiles(conn, f"c.id IN ({', '.join('?' for _ in ids)})", ids)} if ids else {}
    columns: list[Record] = []
    for p in placed:
        if not columns or columns[-1]["name"] != p["list_name"]:
            columns.append({"id": f"synthetic-{p['list_pos']}", "name": p["list_name"], "cards": []})
        tile = tiles.get(p["card_id"])
        if tile:  # a card deleted since the build simply drops out
            columns[-1]["cards"].append({**tile, "reason": p["reason"], "score": p["score"]})
    return build, columns


def card_tile(conn: sqlite3.Connection, card_id: str) -> Record:
    tiles = _card_tiles(conn, "c.id = ?", [card_id])
    if not tiles:
        raise LookupError(f"no card {card_id!r}")
    return tiles[0]


def board_columns(conn: sqlite3.Connection, board_id: str, filters: BoardFilters) -> list[Record]:
    where = ["c.board_id = ?"]
    params: list[Any] = [board_id]
    match filters.status:
        case "open":
            where.append("c.closed = 0")
        case "archived":
            where.append("c.closed = 1")
        case "local":
            where.append("c.local_modified = 1")
    if filters.q:
        # Text, any ref form (shortLink, id, id suffix), attachment file names, comment text.
        like = f"%{filters.q}%"
        ref_ids = refs.resolve_many(conn, "card", filters.q)
        where.append(
            "(c.name LIKE ? OR c.description LIKE ? OR c.short_link = ?"
            " OR EXISTS (SELECT 1 FROM attachments a WHERE a.card_id = c.id AND a.name LIKE ?)"
            " OR EXISTS (SELECT 1 FROM comments cm WHERE cm.card_id = c.id AND cm.text LIKE ?)"
            + (f" OR c.id IN ({', '.join('?' for _ in ref_ids)})" if ref_ids else "") + ")"
        )
        params += [like, like, filters.q, like, like, *ref_ids]
    if filters.label:
        where.append("EXISTS (SELECT 1 FROM card_labels cl WHERE cl.card_id = c.id AND cl.label_id = ?)")
        params.append(filters.label)
    if filters.member:
        where.append("EXISTS (SELECT 1 FROM card_members cm WHERE cm.card_id = c.id AND cm.member_id = ?)")
        params.append(filters.member)

    by_list: dict[str, list[Record]] = {}
    for card in _card_tiles(conn, " AND ".join(where), params):
        by_list.setdefault(card["list_id"], []).append(card)
    lists = query.rows(
        conn, "SELECT id, name FROM lists WHERE board_id = ? AND deleted = 0 AND closed = 0 ORDER BY pos",
        (board_id,),
    )
    for lst in lists:
        lst["cards"] = by_list.get(lst["id"], [])
    return lists


def card_panel(conn: sqlite3.Connection, layer: LocalLayer, card_id: str) -> Record:
    card = layer.card(card_id)
    card["list_name"] = (query.rows(conn, "SELECT name FROM lists WHERE id = ?", (card["list_id"],)) or [{}])[0].get(
        "name")
    card["board_name"] = (query.rows(conn, "SELECT name FROM boards WHERE id = ?", (card["board_id"],)) or [{}])[
        0].get("name")
    card["lists"] = query.rows(
        conn, "SELECT id, name FROM lists WHERE board_id = ? AND deleted = 0 AND closed = 0 ORDER BY pos",
        (card["board_id"],),
    )
    card["labels"] = card_tile(conn, card_id)["labels"]
    card["checklists"] = [
        {**cl, "items": query.rows(
            conn, "SELECT id, name, state, local_modified FROM eff_check_items WHERE checklist_id = ? ORDER BY pos",
            (cl["id"],))}
        for cl in query.rows(
            conn, "SELECT id, name FROM checklists WHERE card_id = ? AND deleted = 0 ORDER BY pos", (card_id,))
    ]
    card["notes"] = layer.notes(card_id)
    card["pending"] = [p for p in layer.pending() if p["kind"] == "card" and p["id"] == card_id]
    card["ops"] = layer.ops(target_id=card_id, limit=50)
    mirror = {}
    if not card["local_new"]:
        mirror = query.card_detail(conn, card_id)
    for key in ("members", "custom_fields", "comments", "activity"):
        card[key] = mirror.get(key, [])
    card["attachments"] = attachments.for_card(conn, card_id)
    card["versions"] = query.history(conn, "card", card_id) if not card["local_new"] else []
    return card


def attachment_view(conn: sqlite3.Connection, data_dir: Path, attachment_id: str) -> Record:
    """Everything the viewer needs: the file's rendered content by kind,
    neighbours on the same card, and why it can't be shown if it can't."""
    att = attachments.get(conn, attachment_id)
    siblings = attachments.for_card(conn, att.card_id)
    index = next(i for i, s in enumerate(siblings) if s.id == att.id)
    card = conn.execute("SELECT name, board_id, short_link FROM eff_cards WHERE id = ?", (att.card_id,)).fetchone()
    view: Record = {
        "att": att,
        "card_name": card["name"] if card else att.card_id,
        "card_ref": (card["short_link"] if card else None) or att.card_id,
        "board_id": card["board_id"] if card else None,
        "position": f"{index + 1} / {len(siblings)}",
        "prev": siblings[index - 1] if index > 0 else None,
        "next": siblings[index + 1] if index + 1 < len(siblings) else None,
        "error": None, "html": None, "lines": None,
        "runnable": att.ext in runner.RUNNABLE_EXTS and att.is_local,
    }
    try:
        path = attachments.local_file(data_dir, att)
        if att.kind == "markdown":
            text = attachments.read_text(path)
            view["html"] = markdown.render(text, dollars=True)
            view["lines"] = highlight.code_lines(text, language="markdown")
        elif att.kind == "text":
            view["lines"] = highlight.code_lines(attachments.read_text(path), filename=att.name)
    except (FileNotFoundError, PermissionError, ValueError) as exc:
        view["error"] = str(exc)
    return view


def audit(conn: sqlite3.Connection, layer: LocalLayer) -> Record:
    return {
        "pending": layer.pending(),
        "ops": layer.ops(limit=200),
        "runs": query.rows(conn, "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 20"),
        "calls": query.api_calls(conn, limit=100),
        "counts": query.status(conn)["counts"],
    }


def pretty(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)
