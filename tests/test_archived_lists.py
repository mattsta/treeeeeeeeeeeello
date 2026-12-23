"""A card in an archived list is archived too (Trello hides it): every view agrees."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from treeeeeeeeeeeello import query, report
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.plugins import cards as plugin_cards
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web import views

from .test_report import every_metric, seed

SOMEDAY = {"c3", "c4", "c5"}  # the open cards of list l2 on board b1


@pytest.fixture
def store(tmp_path: Path) -> tuple[sqlite3.Connection, LocalLayer]:
    s = Store(tmp_path / "store.sqlite3")
    layer = LocalLayer(s.conn, actor="test")
    seed(s.conn)
    s.conn.execute("UPDATE lists SET closed = 1 WHERE id = 'l2'")
    s.conn.commit()
    return s.conn, layer


def test_report_counts_them_as_archived(store) -> None:
    conn, _ = store
    sc = report.scope(conn)
    data = report.build(conn, sc)
    assert (data["totals"]["open"], data["totals"]["archived"]) == (3, 4)
    assert data["quiet_lists"] == []  # an archived list is not "quiet", it is gone
    for metric, shown in every_metric(data):
        assert len(report.cards(conn, sc.board_ids, metric)) == shown, metric
    stale = {c["id"] for c in report.cards(conn, sc.board_ids, "stale:stale")}
    assert not stale & SOMEDAY


def test_plugins_and_cli_leave_them_out_of_open(store) -> None:
    conn, _ = store
    assert not {c["id"] for c in plugin_cards.load(conn)} & SOMEDAY
    archived = {c["id"] for c in plugin_cards.load(conn, status="archived")}
    assert SOMEDAY <= archived
    assert all(
        c["list_closed"]
        for c in plugin_cards.load(conn, status="archived")
        if c["id"] in SOMEDAY
    )
    assert not {c["id"] for c in query.cards(conn)} & SOMEDAY
    assert SOMEDAY <= {c["id"] for c in query.cards(conn, status="archived")}
    alpha = next(b for b in query.boards(conn) if b["id"] == "b1")
    assert (alpha["open_cards"], alpha["archived_cards"]) == (2, 3)


def test_board_page_shows_the_archived_list_only_when_asked(store) -> None:
    conn, _ = store

    def shown(status: str) -> dict:
        return {
            lst["id"]: (lst["closed"], {c["id"] for c in lst["cards"]})
            for lst in views.board_columns(
                conn, "b1", views.BoardFilters(status=status)
            )
        }

    assert "l2" not in shown("open")
    assert shown("archived") == {"l2": (1, SOMEDAY)}
    assert shown("all")["l2"] == (1, SOMEDAY)
    assert list(shown("all")) == ["l1", "l2"]  # archived lists after the open ones


def test_panel_names_the_cards_real_list(store) -> None:
    conn, layer = store
    card = views.card_panel(conn, layer, "c3")
    current = [lst for lst in card["lists"] if lst["id"] == card["list_id"]]
    assert current and current[0]["closed"] == 1 and card["list_closed"]
