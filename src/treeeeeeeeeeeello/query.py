"""Read-side API over the local store. Everything returns plain dicts/lists so
it is equally usable from the CLI, notebooks, or a future local UI server."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import refs, store

Record = dict[str, Any]


def connect_readonly(db_path: Path, allow_upgrade: bool = True) -> sqlite3.Connection:
    """Read-only connection. An outdated store schema is upgraded first (a
    notice goes to stderr), or refused when allow_upgrade=False."""
    if not db_path.exists():
        raise FileNotFoundError(
            f"no local store at {db_path}; run `treeeeeeeeeeeello fetch-all` first"
        )
    if (old := store.ensure_schema(db_path, allow_upgrade)) is not None:
        print(
            f"upgraded store schema v{old} → v{store.SCHEMA_VERSION}", file=sys.stderr
        )
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    store.register_functions(conn)
    return conn


def rows(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] | list[Any] = ()
) -> list[Record]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# A mirror card `c` that is not archived itself and not in an archived list (Trello
# hides those too). eff_cards carries the same rules as `open_on_board`,
# `board_closed` and `is_open`.
OPEN_ON_BOARD = (
    "c.closed = 0 AND NOT EXISTS"
    " (SELECT 1 FROM lists ol WHERE ol.id = c.list_id AND ol.closed = 1)"
)
# On a closed (or deleted) board: out of reach, so neither open nor archived.
BOARD_CLOSED = (
    "EXISTS (SELECT 1 FROM boards ob WHERE ob.id = c.board_id"
    " AND (ob.closed = 1 OR ob.deleted = 1))"
)
OPEN_CARD = f"{OPEN_ON_BOARD} AND NOT {BOARD_CLOSED}"


def _in(column: str, values: list[str]) -> str:
    return f"{column} IN ({', '.join('?' for _ in values)})"


def boards(conn: sqlite3.Connection, include_closed: bool = False) -> list[Record]:
    return rows(
        conn,
        "SELECT b.short_link AS ref, b.id, b.name, b.closed, b.date_last_activity,"
        " (SELECT count(*) FROM lists l WHERE l.board_id = b.id AND l.deleted = 0 AND l.closed = 0) AS lists,"
        f" (SELECT count(*) FROM cards c WHERE c.board_id = b.id AND c.deleted = 0 AND {OPEN_ON_BOARD}) AS open_cards,"
        f" (SELECT count(*) FROM cards c WHERE c.board_id = b.id AND c.deleted = 0 AND NOT ({OPEN_ON_BOARD})) AS archived_cards,"
        " s.last_fetched_at"
        " FROM boards b LEFT JOIN sync_state s ON s.board_id = b.id"
        " WHERE b.deleted = 0"
        + ("" if include_closed else " AND b.closed = 0")
        + " ORDER BY b.name",
    )


def board_scope(conn: sqlite3.Connection, board: str | None) -> list[str] | None:
    """Resolve a --board filter. A name shared by several boards selects all of them."""
    if board is None:
        return None
    found = refs.resolve_many(conn, "board", board)
    if not found:
        raise refs.RefError(f"no board matching {board!r}")
    return found


def lists(
    conn: sqlite3.Connection, board: str | None = None, include_closed: bool = False
) -> list[Record]:
    where = ["l.deleted = 0"]
    params: list[Any] = []
    if (board_ids := board_scope(conn, board)) is not None:
        where.append(_in("l.board_id", board_ids))
        params += board_ids
    if not include_closed:
        where.append("l.closed = 0")
        if board is None:
            where.append("b.closed = 0 AND b.deleted = 0")
    return rows(
        conn,
        "SELECT l.id AS ref, b.name AS board, l.name, l.closed,"
        " (SELECT count(*) FROM cards c WHERE c.list_id = l.id AND c.deleted = 0 AND c.closed = 0) AS open_cards"
        f" FROM lists l JOIN boards b ON b.id = l.board_id WHERE {' AND '.join(where)}"
        " ORDER BY b.name, l.pos",
        params,
    )


def cards(
    conn: sqlite3.Connection,
    board: str | None = None,
    list_ref: str | None = None,
    label: str | None = None,
    member: str | None = None,
    search: str | None = None,
    status: str = "open",
    limit: int | None = None,
) -> list[Record]:
    """Filter cards. Every ref accepts id, shortLink/URL, name, or unique id suffix
    (see refs.py); filters combine with AND, and --board scopes --list/--label.

    status: open | archived | closed-board | all | overdue | due-complete. Cards on a
    closed board count only under closed-board and all.
    """
    where = ["1 = 1"]
    params: list[Any] = []
    board_ids = board_scope(conn, board)
    if board_ids is not None:
        where.append(_in("c.board_id", board_ids))
        params += board_ids
    for kind, ref, clause in (
        ("list", list_ref, "c.list_id IN ({})"),
        (
            "label",
            label,
            "EXISTS (SELECT 1 FROM card_labels cl WHERE cl.card_id = c.id AND cl.label_id IN ({}))",
        ),
        (
            "member",
            member,
            "EXISTS (SELECT 1 FROM card_members cm WHERE cm.card_id = c.id AND cm.member_id IN ({}))",
        ),
    ):
        if ref is None:
            continue
        ids = refs.resolve_many(conn, kind, ref, board_ids)
        if not ids:
            scope = f" on board {board!r}" if board else ""
            raise refs.RefError(f"no {kind} matching {ref!r}{scope}")
        where.append(clause.format(", ".join("?" for _ in ids)))
        params += ids
    if search:
        where.append("(c.name LIKE ? OR c.description LIKE ?)")
        params += [f"%{search}%", f"%{search}%"]
    match status:
        case "open":
            where.append(OPEN_CARD)
        case "archived":
            where.append(f"NOT ({OPEN_ON_BOARD}) AND NOT {BOARD_CLOSED}")
        case "closed-board":
            where.append(BOARD_CLOSED)
        case "overdue":
            where.append(
                f"{OPEN_CARD} AND c.due IS NOT NULL AND c.due_complete = 0"
                " AND c.due < strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
            )
        case "due-complete":
            where.append(f"c.due_complete = 1 AND NOT {BOARD_CLOSED}")
        case "all":
            pass
        case _:
            raise ValueError(f"unknown status {status!r}")
    sql = (
        "SELECT c.short_link AS ref, co.id, co.id_short, co.board, co.list, co.name, co.labels, co.due,"
        " co.due_complete,"
        " co.check_done || '/' || co.check_total AS checklist, co.comment_count AS comments,"
        " co.attachment_count AS attachments, co.closed, co.date_last_activity, co.url"
        " FROM card_overview co JOIN cards c ON c.id = co.id"
        f" WHERE {' AND '.join(where)}"
        " ORDER BY co.board, (SELECT pos FROM lists WHERE id = c.list_id), c.pos"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    return rows(conn, sql, params)


def card_detail(conn: sqlite3.Connection, selector: str) -> Record:
    card_id = refs.resolve_one(conn, "card", selector)
    card = rows(conn, "SELECT * FROM card_overview WHERE id = ?", (card_id,))[0]
    base = rows(
        conn,
        "SELECT short_link AS ref, description, start, created_at, deleted FROM cards WHERE id = ?",
        (card_id,),
    )[0]
    card.update(base)
    card["members"] = rows(
        conn,
        "SELECT m.username, m.full_name FROM card_members cm JOIN members m ON m.id = cm.member_id"
        " WHERE cm.card_id = ?",
        (card_id,),
    )
    card["checklists"] = [
        {
            **cl,
            "items": rows(
                conn,
                "SELECT name, state, due FROM check_items WHERE checklist_id = ? ORDER BY pos",
                (cl["id"],),
            ),
        }
        for cl in rows(
            conn,
            "SELECT id, name FROM checklists WHERE card_id = ? AND deleted = 0 ORDER BY pos",
            (card_id,),
        )
    ]
    card["custom_fields"] = rows(
        conn,
        "SELECT f.name, f.type, i.value_text,"
        " (SELECT json_extract(o.value, '$.value.text') FROM json_each(json_extract(f.raw, '$.options')) o"
        "   WHERE json_extract(o.value, '$.id') = i.option_id) AS option"
        " FROM custom_field_items i JOIN custom_fields f ON f.id = i.custom_field_id WHERE i.card_id = ?",
        (card_id,),
    )
    card["attachments"] = rows(
        conn,
        "SELECT a.name, a.url, a.mime_type, a.bytes, f.local_path FROM attachments a"
        " LEFT JOIN attachment_files f ON f.attachment_id = a.id WHERE a.card_id = ? ORDER BY a.date",
        (card_id,),
    )
    card["comments"] = rows(
        conn,
        "SELECT date, username, text FROM comments WHERE card_id = ? ORDER BY date",
        (card_id,),
    )
    card["activity"] = rows(
        conn,
        "SELECT a.date, a.type, m.username FROM actions a LEFT JOIN members m ON m.id = a.member_id"
        " WHERE a.card_id = ? AND a.type != 'commentCard' ORDER BY a.date",
        (card_id,),
    )
    return card


def history(conn: sqlite3.Connection, kind: str, object_id: str) -> list[Record]:
    """Every stored version of one object, with the top-level keys that changed."""
    versions = rows(
        conn,
        "SELECT v.seq, v.observed_at, v.deleted, v.sync_run_id, v.raw FROM object_versions v"
        " WHERE v.kind = ? AND v.id = ? ORDER BY v.seq",
        (kind, object_id),
    )
    previous: dict[str, Any] = {}
    out = []
    for version in versions:
        raw = json.loads(version.pop("raw"))
        version["changed"] = sorted(
            k for k in raw.keys() | previous.keys() if raw.get(k) != previous.get(k)
        )
        out.append(version)
        previous = raw
    return out


def status(conn: sqlite3.Connection) -> Record:
    counts = {
        table: conn.execute(
            f"SELECT count(*) FROM {table}"
            + (" WHERE deleted = 0" if table in ("boards", "lists", "cards") else "")
        ).fetchone()[0]
        for table in (
            "boards",
            "lists",
            "cards",
            "checklists",
            "check_items",
            "attachments",
            "actions",
            "members",
            "object_versions",
            "api_calls",
        )
    }
    counts["comments"] = conn.execute("SELECT count(*) FROM comments").fetchone()[0]
    counts["attachment_files_stored"] = conn.execute(
        "SELECT count(*) FROM attachment_files"
    ).fetchone()[0]
    counts["attachment_files_missing"] = conn.execute(
        "SELECT count(*) FROM attachments a WHERE a.is_upload = 1"
        " AND NOT EXISTS (SELECT 1 FROM attachment_files f WHERE f.attachment_id = a.id)"
    ).fetchone()[0]
    return {
        "counts": counts,
        "last_runs": rows(conn, "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 5"),
        "boards": rows(
            conn,
            "SELECT b.name, s.date_last_activity, s.last_fetched_at, s.last_full_sync_at, s.last_action_id"
            " FROM sync_state s LEFT JOIN boards b ON b.id = s.board_id ORDER BY b.name",
        ),
    }


def api_calls(
    conn: sqlite3.Connection, run_id: int | None = None, limit: int = 50
) -> list[Record]:
    if run_id is None:
        latest = conn.execute("SELECT max(id) FROM sync_runs").fetchone()[0]
        run_id = latest
    return rows(
        conn,
        "SELECT id, at, path, status, attempt, duration_ms, response_bytes, token_remaining, key_remaining"
        " FROM api_calls WHERE sync_run_id IS ? ORDER BY id LIMIT ?",
        (run_id, limit),
    )


def search(conn: sqlite3.Connection, q: str, limit: int = 50) -> Record:
    """One query across everything: any ref form (id, shortLink, URL, id
    suffix, name) and free text over cards, boards, attachments, and comments.

    `exact` is set when q resolves to exactly one card or board by ref, so
    callers can jump straight to it."""
    q = q.strip()
    out: Record = {
        "q": q,
        "exact": None,
        "cards": [],
        "boards": [],
        "attachments": [],
        "comments": [],
    }
    if not q:
        return out
    for kind in ("card", "board"):
        found = refs.resolve_many(conn, kind, q)
        if (
            len(found) == 1
            and not out["exact"]
            and (kind == "card" or not refs.resolve_many(conn, "card", q))
        ):
            out["exact"] = {"kind": kind, "id": found[0]}
    like = f"%{q}%"
    ref_ids = refs.resolve_many(conn, "card", q)
    out["cards"] = rows(
        conn,
        "SELECT c.id, c.short_link AS ref, c.name, c.closed, b.name AS board, l.name AS list, c.board_id, c.list_id,"
        " b.workspace_id, w.display_name AS workspace"
        " FROM eff_cards c JOIN boards b ON b.id = c.board_id LEFT JOIN lists l ON l.id = c.list_id"
        " LEFT JOIN workspaces w ON w.id = b.workspace_id"
        f" WHERE c.name LIKE ? OR c.description LIKE ? OR c.short_link = ?"
        f"{' OR c.id IN (' + ', '.join('?' for _ in ref_ids) + ')' if ref_ids else ''}"
        " ORDER BY c.closed, c.date_last_activity DESC LIMIT ?",
        [like, like, q, *ref_ids, limit],
    )
    out["boards"] = rows(
        conn,
        "SELECT id, short_link AS ref, name, closed FROM boards WHERE deleted = 0"
        " AND (name LIKE ? OR short_link = ? OR id = ?) ORDER BY closed, name LIMIT ?",
        [like, q, q, limit],
    )
    out["attachments"] = rows(
        conn,
        "SELECT a.id, a.name, a.card_id, c.short_link AS card_ref, c.name AS card, b.name AS board,"
        " l.name AS list, c.board_id, c.list_id, b.workspace_id, w.display_name AS workspace,"
        " (f.attachment_id IS NOT NULL) AS stored"
        " FROM attachments a JOIN eff_cards c ON c.id = a.card_id JOIN boards b ON b.id = c.board_id"
        " LEFT JOIN lists l ON l.id = c.list_id LEFT JOIN attachment_files f ON f.attachment_id = a.id"
        " LEFT JOIN workspaces w ON w.id = b.workspace_id"
        " WHERE a.name LIKE ? OR a.id = ? ORDER BY a.date DESC LIMIT ?",
        [like, q, limit],
    )
    out["comments"] = rows(
        conn,
        "SELECT cm.id, cm.card_id, c.short_link AS card_ref, c.name AS card, b.name AS board, c.board_id,"
        " c.list_id, l.name AS list, b.workspace_id, w.display_name AS workspace,"
        " cm.date, cm.username, substr(cm.text, 1, 240) AS text"
        " FROM comments cm JOIN eff_cards c ON c.id = cm.card_id JOIN boards b ON b.id = c.board_id"
        " LEFT JOIN lists l ON l.id = c.list_id LEFT JOIN workspaces w ON w.id = b.workspace_id"
        " WHERE cm.text LIKE ? ORDER BY cm.date DESC LIMIT ?",
        [like, limit],
    )
    return out


def export_state(
    conn: sqlite3.Connection, progress: Callable[..., None] | None = None
) -> Record:
    """Nested board → lists → cards document of current state (interop / UI seed)."""
    out: Record = {"boards": []}
    boards = rows(
        conn, "SELECT id, name, closed, url FROM boards WHERE deleted = 0 ORDER BY name"
    )
    for done, board in enumerate(boards):
        if progress:
            progress(f"exporting {board['name']}", done, len(boards))
        board["labels"] = rows(
            conn,
            "SELECT id, name, color FROM labels WHERE board_id = ? AND deleted = 0",
            (board["id"],),
        )
        board["lists"] = []
        for lst in rows(
            conn,
            "SELECT id, name, closed, pos FROM lists WHERE board_id = ? AND deleted = 0"
            " ORDER BY pos",
            (board["id"],),
        ):
            lst["cards"] = [
                card_detail(conn, c["id"])
                for c in rows(
                    conn,
                    "SELECT id FROM cards WHERE list_id = ? AND deleted = 0 ORDER BY pos",
                    (lst["id"],),
                )
            ]
            board["lists"].append(lst)
        out["boards"].append(board)
    return out
