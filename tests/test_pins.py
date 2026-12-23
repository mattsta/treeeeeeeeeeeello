"""Pins: laid over the rules' placements, kept across rebuilds, undone without a trace."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.plugins import pins, synthetic
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer
from .test_report import seed

BOARD = '[source]\nboards = ["Alpha", "Beta"]\n[layout]\ngroup_by = "board"\n'


def prepare(db: Path) -> sqlite3.Connection:
    conn = Store(db).conn
    LocalLayer(conn, actor="test")
    seed(conn)
    synthetic.define(conn, "Mine", BOARD)
    synthetic.build(conn, "Mine")
    return conn


@pytest.fixture
def conn(tmp_path: Path):
    c = prepare(tmp_path / "store.sqlite3")
    yield c
    c.close()


def shown(conn: sqlite3.Connection) -> dict[str, list[str]]:
    build = synthetic.latest_build(conn, "Mine")
    assert build
    out: dict[str, list[str]] = {}
    for p in synthetic.placements(conn, build["id"]):
        out.setdefault(p["list_name"], []).append(p["card_id"])
    return out


def test_pin_survives_rebuilds_and_unpin_restores(conn) -> None:
    before = shown(conn)
    assert before["Beta"] == ["c6"] and len(before["Alpha"]) == 5
    assert synthetic.pin(conn, "Mine", "c1", "Beta", "test") == "Beta"
    assert synthetic.pin(conn, "Mine", "c3", "Beta", "test") == "Beta"
    assert shown(conn)["Beta"] == ["c3", "c1", "c6"]  # newest pin first
    synthetic.build(conn, "Mine")
    assert shown(conn)["Beta"] == ["c3", "c1", "c6"]
    boards = conn.execute("SELECT board_id FROM eff_cards WHERE id = 'c1'").fetchone()
    assert boards[0] == "b1"  # the real board is untouched
    assert not conn.execute("SELECT 1 FROM local_ops").fetchall()
    synthetic.pin(conn, "Mine", "c3", None, "test")
    synthetic.pin(conn, "Mine", "c1", "Alpha", "test")  # back where the rules had it
    assert shown(conn) == before and not pins.active(conn, "Mine")


def test_pin_says_what_the_rules_chose(conn) -> None:
    synthetic.pin(conn, "Mine", "c1", "Beta", "test")
    build = synthetic.latest_build(conn, "Mine")
    assert build
    row = next(
        p for p in synthetic.placements(conn, build["id"]) if p["card_id"] == "c1"
    )
    assert row["pinned_from"] == "Alpha" and "the rules chose Alpha" in row["reason"]


def test_repeating_a_pin_records_nothing_new(conn) -> None:
    for _ in range(3):
        synthetic.pin(conn, "Mine", "c1", "Beta", "test")
    synthetic.pin(conn, "Mine", "c2", None, "test")
    assert conn.execute("SELECT count(*) FROM synthetic_pins").fetchone()[0] == 1


def test_refusals(conn) -> None:
    with pytest.raises(pins.PinError, match="no column"):
        synthetic.pin(conn, "Mine", "c1", "Nowhere", "test")
    with pytest.raises(pins.PinError, match="is not on"):
        synthetic.pin(conn, "Mine", "c7", "Beta", "test")
    synthetic.define(conn, "One", '[layout]\ngroup_by = "none"\n')
    synthetic.build(conn, "One")
    with pytest.raises(pins.PinError, match="can't be pinned"):
        synthetic.pin(conn, "One", "c1", "Cards", "test")


def test_a_column_emptied_by_the_rules_stays_while_pinned(conn) -> None:
    synthetic.pin(conn, "Mine", "c1", "Beta", "test")
    synthetic.define(conn, "Mine", BOARD.replace(', "Beta"', ""))
    synthetic.build(conn, "Mine")
    assert shown(conn)["Beta"] == ["c1"]


def test_empty_categories_are_columns_before_leftovers() -> None:
    toml = '[classify]\ncategories = ["a", "b"]\n[layout]\ngroup_by = "category"\n'
    rules = [
        {"list_name": n, "list_pos": i, "card_id": c, "reason": ""}
        for i, n, c in ((0, "c", "1"), (1, "a", "2"), (2, "(none of these)", "3"))
    ]
    want = ["c", "a", "b", "(none of these)"]
    for pinned in ({}, {"1": "b"}, {"2": "(none of these)"}):
        placed = pins.overlay(
            rules, {c: {"id": 1, "list_name": n} for c, n in pinned.items()}
        )
        assert synthetic.column_names(toml, placed) == want  # pinning moves no column


def test_pin_and_unpin_on_the_page(web_server: WebServer) -> None:
    prepare(AppConfig(path=None, data_dir=web_server.data_dir).db_path).close()
    page = web_server.get("/s/Mine").text
    assert "pin.js" in page and "data-unpin" not in page
    assert web_server.post("/s/Mine/pin", data={"card": "c1", "to": "Beta"}).is_success
    assert 'data-unpin="c1"' in web_server.get("/s/Mine").text
    refused = web_server.post("/s/Mine/pin", data={"card": "c1", "to": "Nope"})
    assert refused.status_code == 400
    assert web_server.post("/s/Mine/pin", data={"card": "c1"}).is_success
    assert "data-unpin" not in web_server.get("/s/Mine").text
