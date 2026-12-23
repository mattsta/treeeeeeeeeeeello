"""The card rows plugins operate on: effective state (mirror + local edits),
enriched with the fields analysis usually needs."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from .. import query, refs


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def load(
    conn: sqlite3.Connection,
    boards: list[str] | None = None,
    workspaces: list[str] | None = None,
    status: str = "open",
    ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Cards in scope. `boards`: board refs (any ref form); `workspaces`: Trello
    workspace short names or ids; `status`: open | archived | closed-board (cards on
    closed boards, which are neither) | all; `ids`: exact card ids."""
    where, params = ["1 = 1"], []
    if ids is not None:
        where.append(f"c.id IN ({', '.join('?' for _ in ids) or 'NULL'})")
        params += ids
    if boards:
        ids = [i for ref in boards for i in refs.resolve_many(conn, "board", ref)]
        if not ids:
            raise LookupError(f"no boards match {boards}")
        where.append(f"c.board_id IN ({', '.join('?' for _ in ids)})")
        params += ids
    if workspaces:
        where.append(
            "b.workspace_id IN (SELECT id FROM workspaces WHERE id IN ({0}) OR name IN ({0}))".format(
                ", ".join("?" for _ in workspaces)
            )
        )
        params += workspaces * 2
    if status == "open":
        where.append("c.is_open = 1")
    elif status == "archived":
        where.append("c.open_on_board = 0 AND c.board_closed = 0")
    elif status == "closed-board":
        where.append("c.board_closed = 1")
    elif status != "all":
        raise ValueError(f"unknown status {status!r}")

    rows = query.rows(
        conn,
        "SELECT c.id, c.name, c.description, c.closed, c.list_closed, c.due, c.due_complete, c.pos, c.short_link,"
        " c.date_last_activity, c.local_modified, c.local_new, c.board_id, b.name AS board, c.list_id, l.name AS list,"
        " w.display_name AS workspace,"
        " l.pos AS list_pos, b.workspace_id, m.created_at,"
        " (SELECT count(*) FROM eff_check_items i WHERE i.card_id = c.id) AS check_total,"
        " (SELECT count(*) FROM eff_check_items i WHERE i.card_id = c.id AND i.state = 'complete') AS check_done,"
        " (SELECT count(*) FROM comments cm WHERE cm.card_id = c.id) AS comments,"
        " (SELECT count(*) FROM attachments a WHERE a.card_id = c.id) AS attachments"
        " FROM eff_cards c JOIN boards b ON b.id = c.board_id LEFT JOIN lists l ON l.id = c.list_id"
        " LEFT JOIN workspaces w ON w.id = b.workspace_id"
        " LEFT JOIN cards m ON m.id = c.id"
        f" WHERE {' AND '.join(where)} ORDER BY b.name, l.pos, c.pos",
        params,
    )
    labels: dict[str, list[str]] = {}
    for r in conn.execute(
        "SELECT cl.card_id, COALESCE(NULLIF(lb.name, ''), lb.color) FROM card_labels cl"
        " JOIN labels lb ON lb.id = cl.label_id WHERE lb.deleted = 0"
    ):
        labels.setdefault(r[0], []).append(r[1])
    for row in rows:
        row["labels"] = labels.get(row["id"], [])
    return rows


def input_snapshot(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    """(max object_versions.seq, max local_ops.id): the exact inputs a run saw."""
    seq = conn.execute("SELECT max(seq) FROM object_versions").fetchone()[0]
    op = conn.execute("SELECT max(id) FROM local_ops").fetchone()[0]
    return seq, op


def load_by_ids(conn: sqlite3.Connection, ids: list[str]) -> list[dict[str, Any]]:
    """Specific cards regardless of scope or status (e.g. the anchor of a similarity query)."""
    return load(conn, status="all", ids=ids)
