"""Reports: every number equals the number of cards its drill-down lists."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from treeeeeeeeeeeello import report
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store


def iso(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def seed(conn: sqlite3.Connection) -> None:
    """Two workspaces, three boards (one closed), cards across every bucket."""
    conn.executemany(
        "INSERT INTO workspaces (id, name, display_name, raw) VALUES (?, ?, ?, '{}')",
        [("w1", "one", "One"), ("w2", "two", "Two")],
    )
    conn.executemany(
        "INSERT INTO boards (id, workspace_id, name, closed, short_link, raw) VALUES (?, ?, ?, ?, ?, '{}')",
        [
            ("b1", "w1", "Alpha", 0, "AAAA"),
            ("b2", "w2", "Beta", 0, "BBBB"),
            ("b3", "w1", "Old", 1, "CCCC"),
        ],
    )
    conn.executemany(
        "INSERT INTO lists (id, board_id, name, closed, pos, raw) VALUES (?, ?, ?, 0, 1, '{}')",
        [
            ("l1", "b1", "Doing"),
            ("l2", "b1", "Someday"),
            ("l3", "b2", "Inbox"),
            ("l4", "b3", "X"),
        ],
    )
    cards = [  # id, board, list, closed, last activity (days ago), due (days from now), due_complete, created (days ago)
        ("c1", "b1", "l1", 0, 1, -2, 0, 3),  # overdue, active
        ("c2", "b1", "l1", 0, 20, 3, 0, 40),  # due soon
        ("c3", "b1", "l2", 0, 400, None, 0, 900),  # stale (years)
        ("c4", "b1", "l2", 0, 2000, None, 0, 2000),
        ("c5", "b1", "l2", 0, 100, 30, 1, 150),  # due done
        ("c6", "b2", "l3", 0, 60, 30, 0, 70),  # due later
        ("c7", "b2", "l3", 1, 5, None, 0, 10),  # archived
        (
            "c8",
            "b3",
            "l4",
            0,
            5,
            None,
            0,
            10,
        ),  # on a closed board: out of the default scope
    ]
    for cid, board, lst, closed, active, due, done, created in cards:
        conn.execute(
            "INSERT INTO cards (id, board_id, list_id, name, closed, pos, due, due_complete, short_link,"
            " date_last_activity, created_at, raw) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, '{}')",
            (
                cid,
                board,
                lst,
                f"card {cid}",
                closed,
                iso(-due) if due is not None else None,
                done,
                cid.upper() + "xx",
                iso(active),
                iso(created)[:19] + "Z",
            ),
        )
    conn.execute(
        "INSERT INTO checklists (id, board_id, card_id, name, pos, raw) VALUES ('k1', 'b1', 'c1', 'todo', 1, '{}')"
    )
    conn.executemany(
        "INSERT INTO check_items (id, checklist_id, card_id, name, state, pos, raw)"
        " VALUES (?, 'k1', 'c1', ?, ?, 1, '{}')",
        [("i1", "a", "complete"), ("i2", "b", "incomplete"), ("i3", "c", "incomplete")],
    )
    actions = [
        ("a1", "b1", "c1", "createCard", 3, {}),
        (
            "a2",
            "b1",
            "c1",
            "updateCard",
            1,
            {"listAfter": {"id": "l1"}, "listBefore": {"id": "l2"}},
        ),
        ("a3", "b1", "c2", "commentCard", 20, {"text": "hi"}),
        ("a4", "b2", "c7", "updateCard", 5, {"old": {"closed": False}}),
        ("a5", "b1", "c2", "updateCard", 20, {"old": {"name": "x"}}),
        ("a6", "b1", "c1", "updateCheckItemStateOnCard", 1, {}),
    ]
    for aid, board, card, kind, days, data in actions:
        conn.execute(
            "INSERT INTO actions (id, board_id, card_id, type, date, raw) VALUES (?, ?, ?, ?, ?, ?)",
            (aid, board, card, kind, iso(days), json.dumps({"data": data})),
        )
    conn.commit()


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    store = Store(tmp_path / "store.sqlite3")
    LocalLayer(store.conn, actor="test")  # the eff_* views over mirror + local edits
    seed(store.conn)
    return store.conn


def every_metric(data: dict) -> list[tuple[str, int]]:
    """(metric, number shown) for every drillable figure on the report."""
    t = data["totals"]
    out = [
        ("status:open", t["open"]),
        ("status:archived", t["archived"]),
        ("status:local", t["local"]),
        ("stale:stale", t["stale"]),
        ("checklist:open", data["checklists"]["cards"]),
    ]
    out += [(s["key"], s["count"]) for s in data["stale"]]
    out += [(d["key"], d["count"]) for d in data["due"]]
    for p in data["activity"]["periods"]:
        out += [
            (f"created:{p['period']}", p["created"]),
            (f"activity:{p['period']}", p["cards_active"]),
        ]
    out += [(f"list:{ql['id']}", ql["open"]) for ql in data["quiet_lists"]]
    return out


@pytest.mark.parametrize("grain", ["month", "year"])
@pytest.mark.parametrize("where", [{}, {"workspace": "w1"}, {"board": "BBBB"}])
def test_every_number_matches_its_card_list(
    conn: sqlite3.Connection, grain: str, where: dict
) -> None:
    sc = report.scope(conn, **where)
    data = report.build(conn, sc, grain)
    for metric, shown in every_metric(data):
        assert len(report.cards(conn, sc.board_ids, metric)) == shown, metric


def test_figures(conn: sqlite3.Connection) -> None:
    sc = report.scope(conn)
    assert sorted(sc.board_ids) == ["b1", "b2"]  # the closed board b3 is left out
    data = report.build(conn, sc)
    assert (
        data["totals"]["open"],
        data["totals"]["archived"],
        data["totals"]["stale"],
    ) == (6, 1, 3)
    due = {d["key"]: d["count"] for d in data["due"]}
    assert due == {"due:overdue": 1, "due:soon": 1, "due:later": 1, "due:done": 1}
    assert {s["key"]: s["count"] for s in data["stale"]} == {
        "stale:week": 1,
        "stale:month": 1,
        "stale:quarter": 1,
        "stale:year": 1,
        "stale:years": 1,
        "stale:ancient": 1,
    }
    assert data["checklists"]["open_items"] == 2
    assert [ql["id"] for ql in data["quiet_lists"]] == ["l2"]


def test_activity_kinds(conn: sqlite3.Connection) -> None:
    periods = report.build(conn, report.scope(conn))["activity"]["periods"]
    kinds: dict[str, int] = {}
    for p in periods:
        for k, n in p["kinds"].items():
            kinds[k] = kinds.get(k, 0) + n
    assert kinds == {
        "created": 1,
        "moved": 1,
        "edited": 1,
        "checked": 1,
        "commented": 1,
        "archived": 1,
    }
    this_month = datetime.now(UTC).strftime("%Y-%m")
    assert periods[-1]["period"] == this_month  # gaps filled up to now
    moved = report.cards(conn, ["b1", "b2"], f"activity:{iso(1)[:7]}:moved")
    assert [c["id"] for c in moved] == ["c1"]


def test_bad_input_is_reported(conn: sqlite3.Connection) -> None:
    for metric in (
        "nope:x",
        "stale:forever",
        "due:someday",
        "activity:2026-13-01",
        "activity:2026-01:danced",
    ):
        with pytest.raises(report.ReportError):
            report.cards(conn, ["b1"], metric)
    with pytest.raises(report.ReportError):
        report.scope(conn, workspace="nope")
