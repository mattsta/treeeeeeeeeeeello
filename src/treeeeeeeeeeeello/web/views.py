"""Read models for the web UI: effective (mirror + local) state shaped for templates."""

from __future__ import annotations

import functools
import json
import operator
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import attachments, highlight, markdown, normalize, query, refs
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

        params = {
            k: v
            for k, v in vars(self).items()
            if v and not (k == "status" and v == "open")
        }
        return urlencode(params)


def workspaces_with_boards(conn: sqlite3.Connection) -> list[Record]:
    boards = query.rows(
        conn,
        "SELECT b.id, b.name, b.short_link, b.workspace_id, b.date_last_activity, s.last_fetched_at,"
        " (SELECT count(*) FROM eff_cards c WHERE c.board_id = b.id AND c.is_open = 1) AS open_cards,"
        " (SELECT count(*) FROM local_changes p WHERE p.board_id = b.id) AS local_changes,"
        " json_extract(b.raw, '$.prefs.backgroundColor') AS bg,"
        " json_extract(b.raw, '$.prefs.backgroundBottomColor') AS bg2,"
        " json_extract(b.raw, '$.\"$source\".name') AS source"
        " FROM boards b LEFT JOIN sync_state s ON s.board_id = b.id"
        " WHERE b.deleted = 0 AND b.closed = 0 ORDER BY b.date_last_activity DESC NULLS LAST",
    )
    workspaces = query.rows(
        conn, "SELECT id, name, display_name FROM workspaces ORDER BY display_name"
    )
    by_ws: dict[str | None, list[Record]] = {}
    for board in boards:
        # Trello ids carry their creation time; imported boards' ids don't.
        board["created_at"] = (
            None if board["source"] else normalize.created_at_from_id(board["id"])
        )
        by_ws.setdefault(board["workspace_id"], []).append(board)
    out = [{**ws, "boards": by_ws.pop(ws["id"], [])} for ws in workspaces]
    return [ws for ws in out if ws["boards"]] + (
        [
            {
                "id": None,
                "display_name": "Other",
                "boards": functools.reduce(operator.iadd, by_ws.values(), []),
            }
        ]
        if by_ws
        else []
    )


def board_header(conn: sqlite3.Connection, board_id: str) -> Record:
    rows = query.rows(
        conn,
        "SELECT b.id, b.name, b.short_link, b.url, b.description, b.closed, s.last_fetched_at,"
        " json_extract(b.raw, '$.prefs.backgroundColor') AS bg,"
        " json_extract(b.raw, '$.prefs.backgroundBottomColor') AS bg2"
        " FROM boards b LEFT JOIN sync_state s ON s.board_id = b.id WHERE b.id = ?",
        (board_id,),
    )
    if not rows:
        raise LookupError(f"no board {board_id!r}")
    board = rows[0]
    board["source"] = source_name(conn, board_id)
    board["labels"] = query.rows(
        conn,
        "SELECT id, name, color FROM labels WHERE board_id = ? AND deleted = 0 ORDER BY name, color",
        (board_id,),
    )
    board["members"] = query.rows(
        conn,
        "SELECT m.id, m.username, m.full_name FROM board_members bm JOIN members m ON m.id = bm.member_id"
        " WHERE bm.board_id = ? ORDER BY m.username",
        (board_id,),
    )
    return board


def _card_tiles(
    conn: sqlite3.Connection, where: str, params: list[Any]
) -> list[Record]:
    """Tiles with their badge counts. The counts are one grouped, indexed query each
    for all the cards at once (not a subquery per card): a board page costs the same
    however long the op log grows, and stays cheap under many concurrent readers."""
    cards = query.rows(
        conn,
        "SELECT c.id, c.board_id, c.list_id, c.name, c.closed, c.list_closed, c.pos, c.due, c.due_complete, c.short_link,"
        " b.name AS board_name, l.name AS list_name,"
        " c.local_modified, c.local_new, (c.description IS NOT NULL AND c.description != '') AS has_description"
        f" FROM eff_cards c LEFT JOIN boards b ON b.id = c.board_id LEFT JOIN lists l ON l.id = c.list_id"
        f" WHERE {where} ORDER BY c.pos",
        params,
    )
    if not cards:
        return cards
    ids = [c["id"] for c in cards]
    counts: dict[str, dict[str, int]] = {c: {} for c in ids}
    labels: dict[str, list[Record]] = {}
    # SQLite caps bound parameters per statement: count in slices.
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        marks = ", ".join("?" for _ in part)
        for row in conn.execute(
            f"SELECT i.card_id, count(*), sum(COALESCE(json_extract(p.patch, '$.state'), i.state) = 'complete')"
            f" FROM check_items i LEFT JOIN local_patches p ON p.kind = 'check_item' AND p.id = i.id"
            f" WHERE i.card_id IN ({marks}) GROUP BY i.card_id",
            part,
        ):
            counts[row[0]].update(check_total=row[1], check_done=row[2])
        for key, sql in (
            (
                "comments",
                (
                    f"SELECT card_id, count(*) FROM actions WHERE card_id IN ({marks})"
                    f" AND type = 'commentCard' GROUP BY card_id"
                ),
            ),
            (
                "attachments",
                f"SELECT card_id, count(*) FROM attachments WHERE card_id IN ({marks}) GROUP BY card_id",
            ),
            (
                "notes",
                (
                    f"SELECT target_id, count(*) FROM local_ops WHERE kind = 'card' AND target_id IN ({marks})"
                    f" AND op = 'note' AND CAST(id AS TEXT) NOT IN"
                    f" (SELECT target_id FROM local_ops WHERE kind = 'op' AND op = 'revert') GROUP BY target_id"
                ),
            ),
        ):
            for row in conn.execute(sql, part):
                counts[row[0]][key] = row[1]
        for row in conn.execute(
            f"SELECT cl.card_id, l.name, l.color FROM card_labels cl JOIN labels l ON l.id = cl.label_id"
            f" WHERE cl.card_id IN ({marks}) AND l.deleted = 0",
            part,
        ):
            labels.setdefault(row["card_id"], []).append(
                {"name": row["name"], "color": row["color"]}
            )
    for card in cards:
        n = counts[card["id"]]
        card.update(
            check_total=n.get("check_total", 0),
            check_done=n.get("check_done", 0),
            comments=n.get("comments", 0),
            attachments=n.get("attachments", 0),
            notes=n.get("notes", 0),
            labels=labels.get(card["id"], []),
        )
    return cards


def _own_reason(placed: Record) -> str:
    """Why a card is here, without what its column's heading already says."""
    heading = {
        f"{kind}: {placed['list_name']}"
        for kind in ("snapshot group", "cluster", "category")
    }
    parts = placed["reason"].split("; ")
    return "; ".join(p for p in parts if p not in heading)


def synthetic_columns(
    conn: sqlite3.Connection, name: str
) -> tuple[Record | None, list[Record]]:
    """Latest build of a synthetic workspace as columns of real card tiles,
    each carrying the placement's score and reason."""
    build = plugin_synthetic.latest_build(conn, name)
    if build is None:
        return None, []
    placed = plugin_synthetic.placements(conn, build["id"])
    ids = [p["card_id"] for p in placed]
    tiles = (
        {
            t["id"]: t
            for t in _card_tiles(conn, f"c.id IN ({', '.join('?' for _ in ids)})", ids)
        }
        if ids
        else {}
    )
    toml = conn.execute(
        "SELECT toml FROM synthetic_definitions WHERE id = ?", (build["definition_id"],)
    ).fetchone()[0]
    columns: list[Record] = (
        [
            {"id": f"synthetic-{i}", "name": name, "cards": []}
            for i, name in enumerate(plugin_synthetic.column_names(toml, placed))
        ]
        if placed
        else []
    )
    by_name = {c["name"]: c["cards"] for c in columns}
    for p in placed:
        tile = tiles.get(p["card_id"])
        if tile:  # a card deleted since the build simply drops out
            by_name[p["list_name"]].append(
                {
                    **tile,
                    "reason": _own_reason(p),
                    "score": p["score"],
                    "origin": True,
                    "pinned_from": p["pinned_from"],
                }
            )
    return build, columns


def card_tile(conn: sqlite3.Connection, card_id: str) -> Record:
    tiles = _card_tiles(conn, "c.id = ?", [card_id])
    if not tiles:
        raise LookupError(f"no card {card_id!r}")
    return tiles[0]


def board_columns(
    conn: sqlite3.Connection, board_id: str, filters: BoardFilters
) -> list[Record]:
    where = ["c.board_id = ?"]
    params: list[Any] = [board_id]
    match filters.status:  # on the board's own page, whether or not it is closed
        case "open":
            where.append("c.open_on_board = 1")
        case "archived":
            where.append("c.open_on_board = 0")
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
            + (f" OR c.id IN ({', '.join('?' for _ in ref_ids)})" if ref_ids else "")
            + ")"
        )
        params += [like, like, filters.q, like, like, *ref_ids]
    if filters.label:
        where.append(
            "EXISTS (SELECT 1 FROM card_labels cl WHERE cl.card_id = c.id AND cl.label_id = ?)"
        )
        params.append(filters.label)
    if filters.member:
        where.append(
            "EXISTS (SELECT 1 FROM card_members cm WHERE cm.card_id = c.id AND cm.member_id = ?)"
        )
        params.append(filters.member)

    by_list: dict[str, list[Record]] = {}
    for card in _card_tiles(conn, " AND ".join(where), params):
        by_list.setdefault(card["list_id"], []).append(card)
    # Archived lists (and the cards in them) show under Archived / All, after the
    # open lists, the way Trello's archive keeps them out of the way.
    lists = query.rows(
        conn,
        "SELECT id, name, closed FROM lists WHERE board_id = ? AND deleted = 0"
        + (" AND closed = 0" if filters.status == "open" else "")
        + " ORDER BY closed, pos",
        (board_id,),
    )
    for lst in lists:
        lst["cards"] = by_list.get(lst["id"], [])
    if filters.status == "archived":
        lists = [lst for lst in lists if lst["cards"] or lst["closed"]]
    return lists


def board_lists(conn: sqlite3.Connection, board_id: str) -> dict[str, Record]:
    """Every list of a board, archived ones included, by id: lets a deep link to a
    list the current filter hides say what it is instead of silently missing."""
    return {
        r["id"]: r
        for r in query.rows(
            conn,
            "SELECT id, name, closed FROM lists WHERE board_id = ? AND deleted = 0",
            (board_id,),
        )
    }


def source_name(conn: sqlite3.Connection, board_id: str | None) -> str:
    """What system a board comes from: Trello, or the name of the source it was
    imported from (docs/INTERCHANGE.md)."""
    row = conn.execute(
        """SELECT json_extract(raw, '$."$source".name') FROM boards WHERE id = ?""",
        (board_id,),
    ).fetchone()
    return (row[0] if row else None) or "Trello"


def card_panel(conn: sqlite3.Connection, layer: LocalLayer, card_id: str) -> Record:
    card = layer.card(card_id)
    card["list_name"] = (
        query.rows(conn, "SELECT name FROM lists WHERE id = ?", (card["list_id"],))
        or [{}]
    )[0].get("name")
    ws = (
        query.rows(
            conn,
            "SELECT w.id, w.display_name FROM boards b JOIN workspaces w ON w.id = b.workspace_id"
            " WHERE b.id = ?",
            (card["board_id"],),
        )
        or [{}]
    )[0]
    card["workspace_id"], card["workspace_name"] = ws.get("id"), ws.get("display_name")
    card["board_name"] = (
        query.rows(conn, "SELECT name FROM boards WHERE id = ?", (card["board_id"],))
        or [{}]
    )[0].get("name")
    card["source"] = source_name(conn, card["board_id"])
    # Open lists to move to, plus the card's own list even when it is archived:
    # otherwise the picker would show some other list as the current one.
    card["lists"] = query.rows(
        conn,
        "SELECT id, name, closed FROM lists WHERE board_id = ? AND deleted = 0"
        " AND (closed = 0 OR id = ?) ORDER BY closed, pos",
        (card["board_id"], card["list_id"]),
    )
    card["list_closed"] = any(
        lst["closed"] for lst in card["lists"] if lst["id"] == card["list_id"]
    )
    card["labels"] = card_tile(conn, card_id)["labels"]
    card["checklists"] = [
        {
            **cl,
            "items": query.rows(
                conn,
                "SELECT id, name, state, local_modified FROM eff_check_items WHERE checklist_id = ? ORDER BY pos",
                (cl["id"],),
            ),
        }
        for cl in query.rows(
            conn,
            "SELECT id, name FROM checklists WHERE card_id = ? AND deleted = 0 ORDER BY pos",
            (card_id,),
        )
    ]
    card["notes"] = layer.notes(card_id)
    card["pending"] = [
        p for p in layer.pending() if p["kind"] == "card" and p["id"] == card_id
    ]
    card["ops"] = layer.ops(target_id=card_id, limit=50)
    mirror = {}
    if not card["local_new"]:
        mirror = query.card_detail(conn, card_id)
    for key in ("members", "custom_fields", "comments", "activity"):
        card[key] = mirror.get(key, [])
    card["attachments"] = attachments.for_card(conn, card_id)
    card["versions"] = (
        query.history(conn, "card", card_id) if not card["local_new"] else []
    )
    return card


def attachment_view(
    conn: sqlite3.Connection, data_dir: Path, attachment_id: str
) -> Record:
    """Everything the viewer needs: the file's rendered content by kind,
    neighbours on the same card, and why it can't be shown if it can't."""
    att = attachments.get(conn, attachment_id)
    siblings = attachments.for_card(conn, att.card_id)
    index = next(i for i, s in enumerate(siblings) if s.id == att.id)
    card = conn.execute(
        "SELECT name, board_id, short_link FROM eff_cards WHERE id = ?", (att.card_id,)
    ).fetchone()
    view: Record = {
        "att": att,
        "card_name": card["name"] if card else att.card_id,
        "card_ref": (card["short_link"] if card else None) or att.card_id,
        "board_id": card["board_id"] if card else None,
        "position": f"{index + 1} / {len(siblings)}",
        "prev": siblings[index - 1] if index > 0 else None,
        "next": siblings[index + 1] if index + 1 < len(siblings) else None,
        "error": None,
        "html": None,
        "lines": None,
        "runnable": att.ext in runner.RUNNABLE_EXTS and att.is_local,
    }
    try:
        path = attachments.local_file(data_dir, att)
        if att.kind == "markdown":
            text = attachments.read_text(path)
            view["html"] = markdown.render(text, dollars=True)
            view["lines"] = highlight.code_lines(text, language="markdown")
        elif att.kind == "text":
            view["lines"] = highlight.code_lines(
                attachments.read_text(path), filename=att.name
            )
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


# --- observability ------------------------------------------------------------------


def embedding_profiles_view(config: Any) -> list[Record]:
    from ..embedding import server
    from ..embedding.profiles import from_config

    default, profiles = from_config(config)
    return [
        {
            "name": p.name,
            "default": p.name == default,
            "reference": p.reference,
            "model_file": p.gguf.name,
            "present": p.gguf.exists(),
            "context": p.context,
            "pooling": p.pooling or "(model default)",
            "prompts": p.prompts,
            "port": p.port,
            "healthy": server.healthy(p),
        }
        for p in profiles.values()
    ]


def model_call_view(conn: sqlite3.Connection, call_id: int) -> Record:
    """A call exactly as made, plus a readable breakdown: each input, and the
    response's shape (vectors summarised; the raw body is shown in full too)."""
    from ..models import call_detail

    c = call_detail(conn, call_id)
    try:
        request = json.loads(c["request_body"] or "null")
    except json.JSONDecodeError:
        request = None
    inputs = request.get("input") if isinstance(request, dict) else None
    c["inputs"] = [inputs] if isinstance(inputs, str) else (inputs or [])
    c["request_meta"] = (
        {k: v for k, v in request.items() if k not in ("input", "model")}
        if isinstance(request, dict)
        else {}
    )
    c["vectors"] = []
    try:
        response = json.loads(c["response_body"] or "null")
        for row in (response or {}).get("data", []):
            vec = row.get("embedding") or []
            c["vectors"].append(
                {
                    "index": row.get("index"),
                    "dims": len(vec),
                    "norm": round(sum(x * x for x in vec) ** 0.5, 6),
                    "head": [round(x, 5) for x in vec[:6]],
                }
            )
    except json.JSONDecodeError, AttributeError:
        pass
    c["request_headers"] = json.loads(c["request_headers"] or "{}")
    for key in ("request_body", "response_body"):
        try:
            c[key + "_pretty"] = json.dumps(
                json.loads(c[key] or "null"), indent=2, ensure_ascii=False
            )
        except json.JSONDecodeError:
            c[key + "_pretty"] = c[key]
    return c


def plugin_runs_view(
    conn: sqlite3.Connection, build_id: int | None = None
) -> list[Record]:
    where, params = ("WHERE r.build_id = ?", [build_id]) if build_id else ("", [])
    return query.rows(
        conn,
        "SELECT r.id, r.plugin, r.version, r.kind, r.status, r.cards_in, r.rows_out, r.build_id, r.started_at,"
        " r.error, (SELECT count(*) FROM model_calls m WHERE m.run_id = r.id) AS model_calls,"
        " (SELECT b.name FROM synthetic_builds b WHERE b.id = r.build_id) AS synthetic"
        f" FROM plugin_runs r {where} ORDER BY r.id DESC LIMIT 300",
        params,
    )


def plugin_run_view(conn: sqlite3.Connection, run_id: int) -> Record:
    rows = query.rows(conn, "SELECT * FROM plugin_runs WHERE id = ?", (run_id,))
    if not rows:
        raise LookupError(f"no plugin run {run_id}")
    run = rows[0]
    run["params_pretty"] = json.dumps(
        json.loads(run["params"]), indent=2, ensure_ascii=False
    )
    run["scope_pretty"] = json.dumps(
        json.loads(run["scope"]), indent=2, ensure_ascii=False
    )
    run["results"] = query.rows(
        conn,
        "SELECT r.card_id, r.value, r.reason, r.detail, c.name, c.short_link, c.board_id, b.name AS board"
        " FROM plugin_results r LEFT JOIN eff_cards c ON c.id = r.card_id LEFT JOIN boards b ON b.id = c.board_id"
        " WHERE r.run_id = ? ORDER BY r.value DESC LIMIT 500",
        (run_id,),
    )
    from ..models import calls

    run["calls"] = calls(conn, run_id=run_id, limit=500)
    return run


def card_models_view(conn: sqlite3.Connection, card_id: str) -> Record:
    """What models saw of this card: the calls that included it, the embeddings
    stored for it, and its exact text under every template."""
    from ..models import calls
    from ..plugins import cards as card_rows
    from ..plugins.vectors import TEMPLATES, card_context, compose

    found = card_rows.load_by_ids(conn, [card_id])
    texts = []
    if found:
        ctx = card_context(conn, [card_id]).get(card_id)
        texts = [
            {"template": k, "composition": v, "text": compose(found[0], k, ctx)}
            for k, v in TEMPLATES.items()
        ]
    embeddings = query.rows(
        conn,
        "SELECT profile, template, purpose, prefix, dims, call_id, created_at FROM embeddings"
        " WHERE card_id = ? AND template NOT LIKE 'U:%' ORDER BY created_at DESC",
        (card_id,),
    )
    # Sub-documents per profile/chunker, each with the calls that embedded it (per purpose).
    unit_calls: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in conn.execute(
        "SELECT profile, template, item_key, purpose, call_id FROM embeddings"
        " WHERE card_id = ? AND template LIKE 'U:%' ORDER BY purpose",
        (card_id,),
    ):
        unit_calls.setdefault(
            (r["profile"], r["template"][2:], r["item_key"]), []
        ).append({"purpose": r["purpose"], "call_id": r["call_id"]})
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in query.rows(
        conn,
        "SELECT profile, chunker, unit_key, kind, source_id, idx, of_n, char_start, char_end,"
        " tokens, header, text FROM units WHERE card_id = ?"
        " ORDER BY profile, chunker, kind = 'head' DESC, kind, source_id, idx",
        (card_id,),
    ):
        r["calls"] = unit_calls.get((r["profile"], r["chunker"], r["unit_key"]), [])
        groups.setdefault((r["profile"], r["chunker"]), []).append(r)
    subdocs = [{"profile": p, "chunker": c, "units": u} for (p, c), u in groups.items()]
    return {
        "calls": calls(conn, card_id=card_id, limit=50),
        "embeddings": embeddings,
        "texts": texts,
        "subdocs": subdocs,
    }
