"""Reports over the effective state (mirror + local edits): what is there, what is
alive, what is stuck. Every number comes with the metric key that lists its cards
(`cards(conn, board_ids, metric)`), so any figure can be opened and checked.

Metric keys:
  status:open | status:archived | status:local        cards by state
  stale:<bucket>                                     open cards by last activity age
  due:overdue | due:soon | due:later | due:done      open cards by due state
  checklist:open                                     open cards with unchecked items
  created:<period>                                   cards created in a period (YYYY or YYYY-MM)
  activity:<period>[:<kind>]                         cards with activity of a kind in a period
  list:<list id>                                     open cards in one list
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import query

Record = dict[str, Any]

# (key, label, lower bound days, upper bound days) on days since last activity.
STALE_BUCKETS = (
    ("week", "< 1 week", 0, 7),
    ("month", "1 week – 1 month", 7, 30),
    ("quarter", "1–3 months", 30, 90),
    ("year", "3–12 months", 90, 365),
    ("years", "1–3 years", 365, 1095),
    ("ancient", "> 3 years", 1095, None),
)
STALE_DAYS = 90  # "stale" in summaries: no activity for 3 months

DUE_SOON_DAYS = 7

# Activity kinds, derived from Trello action types (and the action's data for updateCard).
ACTIVITY_KIND_SQL = """
    CASE
      WHEN a.type IN ('createCard', 'copyCard', 'convertToCardFromCheckItem') THEN 'created'
      WHEN a.type = 'commentCard' THEN 'commented'
      WHEN a.type = 'updateCheckItemStateOnCard' THEN 'checked'
      WHEN a.type = 'updateCard' AND json_extract(a.raw, '$.data.listAfter') IS NOT NULL THEN 'moved'
      WHEN a.type = 'updateCard' AND json_extract(a.raw, '$.data.old.closed') IS NOT NULL THEN 'archived'
      ELSE 'edited'
    END"""
ACTIVITY_KINDS = ("created", "moved", "edited", "checked", "commented", "archived")


class ReportError(ValueError):
    pass


@dataclass(frozen=True)
class Scope:
    """Which boards a report covers, and how to say so."""

    board_ids: list[str]
    label: str
    workspace: str | None = None
    board: str | None = None
    closed: bool = False  # closed boards only: a separate set of figures

    def params(self) -> dict[str, str]:
        return {
            k: v
            for k, v in (
                ("workspace", self.workspace),
                ("board", self.board),
                ("closed", "1" if self.closed else None),
            )
            if v
        }


def workspaces(conn: sqlite3.Connection) -> list[Record]:
    return query.rows(
        conn,
        """
        SELECT w.id, COALESCE(w.display_name, w.name) AS name, count(b.id) AS boards
        FROM workspaces w JOIN boards b ON b.workspace_id = w.id AND b.closed = 0 AND b.deleted = 0
        GROUP BY w.id ORDER BY lower(COALESCE(w.display_name, w.name))""",
    )


def scope(
    conn: sqlite3.Connection,
    workspace: str | None = None,
    board: str | None = None,
    closed: bool = False,
) -> Scope:
    """Open boards of everything, one workspace (id), or one board (any board ref).
    `closed`: the closed boards instead. The two are never added together."""
    if board:
        ids = query.board_scope(conn, board) or []
        if not ids:
            raise ReportError(f"no board matching {board!r}")
        name, is_closed = conn.execute(
            "SELECT name, closed FROM boards WHERE id = ?", (ids[0],)
        ).fetchone()
        label = f"{'closed board' if is_closed else 'board'} {name}"
        return Scope(ids, label, board=board)
    sql = f"SELECT id FROM boards WHERE closed = {int(closed)} AND deleted = 0"
    params: list[Any] = []
    label = "all closed boards" if closed else "all open boards"
    if workspace:
        row = conn.execute(
            "SELECT COALESCE(display_name, name) FROM workspaces WHERE id = ?",
            (workspace,),
        ).fetchone()
        if row is None:
            raise ReportError(f"no workspace {workspace!r}")
        sql += " AND workspace_id = ?"
        params.append(workspace)
        label = f"{'closed boards of ' if closed else ''}workspace {row[0]}"
    ids = [r[0] for r in conn.execute(sql, params)]
    return Scope(ids, label, workspace=workspace, closed=closed)


def closed_boards(conn: sqlite3.Connection, sc: Scope) -> Record | None:
    """What a report over open boards leaves out: closed boards in the same scope and
    the cards on them. None when the scope is one board, or already the closed ones."""
    if sc.board or sc.closed:
        return None
    ids = scope(conn, sc.workspace, closed=True).board_ids
    cards = conn.execute(
        f"SELECT count(*) FROM eff_cards WHERE board_id IN {_in(ids)}", ids
    ).fetchone()[0]
    return {"boards": len(ids), "cards": cards}


def _in(ids: list[str]) -> str:
    return "(" + ", ".join("?" for _ in ids) + ")" if ids else "(NULL)"


def _age_days(column: str) -> str:
    return f"(julianday('now') - julianday({column}))"


def _period(column: str, grain: str) -> str:
    return f"substr({column}, 1, {4 if grain == 'year' else 7})"


def _stale_where(key: str) -> str:
    for k, _label, lo, hi in STALE_BUCKETS:
        if k == key:
            age = _age_days("e.date_last_activity")
            return f"{age} >= {lo}" + (f" AND {age} < {hi}" if hi is not None else "")
    raise ReportError(f"unknown staleness bucket {key!r}")


# The effective cards of a scope, with created_at (derived from the Trello id).
# `closed` here means "not open": archived itself or sitting in an archived list.
# Whether the board itself is closed is the scope's business, never mixed in here.
CARDS_SQL = """
    SELECT e.id, e.name, e.board_id, e.list_id, 1 - e.open_on_board AS closed, e.list_closed,
           e.due, e.due_complete, e.short_link,
           e.date_last_activity, e.local_modified, e.local_new, c.created_at,
           b.name AS board, l.name AS list
    FROM eff_cards e
    LEFT JOIN cards c ON c.id = e.id
    JOIN boards b ON b.id = e.board_id
    LEFT JOIN lists l ON l.id = e.list_id
    WHERE e.board_id IN {ids}"""


def build(conn: sqlite3.Connection, sc: Scope, grain: str = "month") -> Record:
    """Everything the report page shows, for one scope."""
    ids = sc.board_ids
    base = CARDS_SQL.format(ids=_in(ids))
    open_ = f"SELECT * FROM ({base}) e WHERE e.closed = 0"

    def one(sql: str, params: list[Any] | None = None) -> Any:
        return conn.execute(sql, [*ids, *(params or [])]).fetchone()[0]

    totals = {
        "boards": len(ids),
        "lists": conn.execute(
            f"SELECT count(*) FROM lists WHERE closed = 0 AND deleted = 0 AND board_id IN {_in(ids)}",
            ids,
        ).fetchone()[0],
        "open": one(f"SELECT count(*) FROM ({open_})"),
        "archived": one(f"SELECT count(*) FROM ({base}) WHERE closed = 1"),
        "local": one(f"SELECT count(*) FROM ({base}) WHERE local_modified = 1"),
        "stale": one(
            f"SELECT count(*) FROM ({open_}) e WHERE {_age_days('e.date_last_activity')} >= {STALE_DAYS}"
        ),
    }
    stale = [
        {
            "key": f"stale:{k}",
            "label": label,
            "count": one(f"SELECT count(*) FROM ({open_}) e WHERE {_stale_where(k)}"),
        }
        for k, label, _lo, _hi in STALE_BUCKETS
    ]
    due = [
        {
            "key": "due:overdue",
            "label": "overdue",
            "count": one(
                f"SELECT count(*) FROM ({open_}) e WHERE {_due_where('overdue')}"
            ),
        },
        {
            "key": "due:soon",
            "label": f"due in {DUE_SOON_DAYS} days",
            "count": one(
                f"SELECT count(*) FROM ({open_}) e WHERE {_due_where('soon')}"
            ),
        },
        {
            "key": "due:later",
            "label": "due later",
            "count": one(
                f"SELECT count(*) FROM ({open_}) e WHERE {_due_where('later')}"
            ),
        },
        {
            "key": "due:done",
            "label": "due date marked complete",
            "count": one(
                f"SELECT count(*) FROM ({open_}) e WHERE {_due_where('done')}"
            ),
        },
    ]
    checklists = query.rows(
        conn,
        f"""
        SELECT e.id, e.name, e.short_link AS ref, e.board, e.list,
               sum(ci.state != 'complete') AS open_items, count(*) AS total_items
        FROM ({open_}) e JOIN eff_check_items ci ON ci.card_id = e.id
        GROUP BY e.id HAVING open_items > 0 ORDER BY open_items DESC, total_items DESC""",
        ids,
    )
    return {
        "scope": sc.label,
        "totals": totals,
        "closed_boards": closed_boards(conn, sc),
        "stale": stale,
        "stale_days": STALE_DAYS,
        "due": due,
        "checklists": {
            "cards": len(checklists),
            "open_items": sum(r["open_items"] for r in checklists),
            "top": checklists[:10],
        },
        "activity": activity(conn, ids, grain),
        "boards": boards(conn, ids),
        "quiet_lists": quiet_lists(conn, ids),
        "generated": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _due_where(key: str) -> str:
    now = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
    soon = f"strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+{DUE_SOON_DAYS} days')"
    match key:
        case "overdue":
            return f"e.due IS NOT NULL AND COALESCE(e.due_complete, 0) = 0 AND e.due < {now}"
        case "soon":
            return f"e.due IS NOT NULL AND COALESCE(e.due_complete, 0) = 0 AND e.due >= {now} AND e.due < {soon}"
        case "later":
            return f"e.due IS NOT NULL AND COALESCE(e.due_complete, 0) = 0 AND e.due >= {soon}"
        case "done":
            return "e.due IS NOT NULL AND e.due_complete = 1"
    raise ReportError(f"unknown due state {key!r}")


def activity(conn: sqlite3.Connection, ids: list[str], grain: str = "month") -> Record:
    """Per period: cards created (from card ids, complete history) and card
    actions by kind (from Trello's action history, which can be incomplete)."""
    if grain not in ("month", "year"):
        raise ReportError(f"unknown grain {grain!r}")
    period = _period("a.date", grain)
    acts = conn.execute(
        f"""
        SELECT {period} AS period, {ACTIVITY_KIND_SQL} AS kind, count(*) AS actions, count(DISTINCT a.card_id) AS cards
        FROM actions a WHERE a.card_id IS NOT NULL AND a.board_id IN {_in(ids)}
        GROUP BY period, kind""",
        ids,
    ).fetchall()
    created = conn.execute(
        f"""
        SELECT {_period("c.created_at", grain)} AS period, count(*) FROM cards c
        WHERE c.deleted = 0 AND c.created_at IS NOT NULL AND c.board_id IN {_in(ids)} GROUP BY period""",
        ids,
    ).fetchall()
    touched = conn.execute(
        f"""
        SELECT {period} AS period, count(DISTINCT a.card_id) FROM actions a
        WHERE a.card_id IS NOT NULL AND a.board_id IN {_in(ids)} GROUP BY period""",
        ids,
    ).fetchall()
    periods: dict[str, Record] = {}

    def row(p: str) -> Record:
        return periods.setdefault(
            p,
            {
                "period": p,
                "created": 0,
                "cards_active": 0,
                "actions": 0,
                "kinds": {k: 0 for k in ACTIVITY_KINDS},
            },
        )

    for p, n in created:
        row(p)["created"] = n
    for p, n in touched:
        row(p)["cards_active"] = n
    for p, kind, n_actions, _n_cards in acts:
        r = row(p)
        r["kinds"][kind] += n_actions
        r["actions"] += n_actions
    ordered = [periods[p] for p in sorted(periods)]
    return {
        "grain": grain,
        "kinds": ACTIVITY_KINDS,
        "periods": _fill_gaps(ordered, grain),
    }


def _fill_gaps(rows: list[Record], grain: str) -> list[Record]:
    """Every period from the first to now, so quiet stretches show as zeros."""
    if not rows:
        return rows
    have = {r["period"]: r for r in rows}
    now = datetime.now(UTC)
    out = []
    if grain == "year":
        for y in range(int(rows[0]["period"]), now.year + 1):
            out.append(have.get(str(y)) or _empty(str(y)))
        return out
    y, m = map(int, rows[0]["period"].split("-"))
    while (y, m) <= (now.year, now.month):
        key = f"{y:04d}-{m:02d}"
        out.append(have.get(key) or _empty(key))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _empty(period: str) -> Record:
    return {
        "period": period,
        "created": 0,
        "cards_active": 0,
        "actions": 0,
        "kinds": {k: 0 for k in ACTIVITY_KINDS},
    }


def boards(conn: sqlite3.Connection, ids: list[str]) -> list[Record]:
    """One row per board: size, staleness, recent life. (FILTER, not sum(): cards
    without a date count as 0, where a sum over only such cards would be NULL.)"""
    base = CARDS_SQL.format(ids=_in(ids))
    age = _age_days("e.date_last_activity")
    return query.rows(
        conn,
        f"""
        SELECT e.board_id AS id, e.board AS name, b.short_link AS ref,
               sum(e.closed = 0) AS open, sum(e.closed = 1) AS archived,
               count(*) FILTER (WHERE e.closed = 0 AND {age} >= {STALE_DAYS}) AS stale,
               count(*) FILTER (WHERE e.closed = 0 AND {age} < 30) AS active_30d,
               count(*) FILTER (WHERE {_age_days("e.created_at")} < 30) AS created_30d,
               max(e.date_last_activity) AS last_activity
        FROM ({base}) e JOIN boards b ON b.id = e.board_id
        GROUP BY e.board_id ORDER BY open DESC""",
        ids,
    )


def quiet_lists(
    conn: sqlite3.Connection, ids: list[str], min_cards: int = 3
) -> list[Record]:
    """Open lists whose open cards all went quiet (newest activity ≥ STALE_DAYS ago)."""
    base = CARDS_SQL.format(ids=_in(ids))
    return query.rows(
        conn,
        f"""
        SELECT e.list_id AS id, e.list AS name, e.board, e.board_id, count(*) AS open,
               max(e.date_last_activity) AS last_activity
        FROM ({base}) e JOIN lists l ON l.id = e.list_id AND l.closed = 0
        WHERE e.closed = 0 GROUP BY e.list_id
        HAVING open >= ? AND {_age_days("max(e.date_last_activity)")} >= {STALE_DAYS}
        ORDER BY open DESC""",
        [*ids, min_cards],
    )


def describe(metric: str) -> str:
    """Human wording of a metric key, for page titles and CSV names."""
    kind, _, arg = metric.partition(":")
    labels = {
        "status:open": "open cards",
        "status:archived": "archived cards",
        "status:local": "cards changed locally",
        "due:overdue": "overdue cards",
        "due:soon": f"cards due in {DUE_SOON_DAYS} days",
        "due:later": "cards due later",
        "due:done": "cards with completed due dates",
        "checklist:open": "cards with unchecked checklist items",
    }
    if metric in labels:
        return labels[metric]
    if kind == "stale":
        label = next((b[1] for b in STALE_BUCKETS if b[0] == arg), arg)
        return (
            f"open cards last active {label} ago"
            if arg != "stale"
            else f"open cards with no activity for {STALE_DAYS}+ days"
        )
    if kind == "created":
        return f"cards created in {arg}"
    if kind == "activity":
        period, _, what = arg.partition(":")
        return f"cards {what or 'active'} in {period}"
    if kind == "list":
        return "open cards in list"
    return metric


def cards(conn: sqlite3.Connection, ids: list[str], metric: str) -> list[Record]:
    """The cards behind one number of the report."""
    kind, _, arg = metric.partition(":")
    base = CARDS_SQL.format(ids=_in(ids))
    params: list[Any] = list(ids)
    match kind, arg:
        case "status", "open":
            where = "e.closed = 0"
        case "status", "archived":
            where = "e.closed = 1"
        case "status", "local":
            where = "e.local_modified = 1"
        case "stale", "stale":
            where = (
                f"e.closed = 0 AND {_age_days('e.date_last_activity')} >= {STALE_DAYS}"
            )
        case "stale", _:
            where = f"e.closed = 0 AND {_stale_where(arg)}"
        case "due", _:
            where = f"e.closed = 0 AND {_due_where(arg)}"
        case "checklist", "open":
            where = (
                "e.closed = 0 AND EXISTS (SELECT 1 FROM eff_check_items ci"
                " WHERE ci.card_id = e.id AND ci.state != 'complete')"
            )
        case "created", _:
            where = f"{_period('e.created_at', _grain(arg))} = ?"
            params.append(arg)
        case "activity", _:
            period, _, what = arg.partition(":")
            if what and what not in ACTIVITY_KINDS:
                raise ReportError(f"unknown activity kind {what!r}")
            kind_filter = f" AND {ACTIVITY_KIND_SQL} = ?" if what else ""
            where = (
                f"e.id IN (SELECT a.card_id FROM actions a WHERE {_period('a.date', _grain(period))} = ?"
                f"{kind_filter})"
            )
            params += [period, *([what] if what else [])]
        case "list", _:
            where = "e.closed = 0 AND e.list_id = ?"
            params.append(arg)
        case _:
            raise ReportError(f"unknown metric {metric!r}")
    return query.rows(
        conn,
        f"""
        SELECT e.id, e.short_link AS ref, e.name, e.board, e.board_id, e.list, e.closed, e.due, e.due_complete,
               e.created_at, e.date_last_activity, e.local_modified,
               (SELECT count(*) FROM eff_check_items ci WHERE ci.card_id = e.id AND ci.state != 'complete') AS open_items
        FROM ({base}) e WHERE {where}
        ORDER BY e.date_last_activity DESC""",
        params,
    )


def _grain(period: str) -> str:
    if len(period) == 4 and period.isdigit():
        return "year"
    if len(period) == 7 and period[4] == "-":
        return "month"
    raise ReportError(f"period must be YYYY or YYYY-MM, not {period!r}")
