"""Closed boards: noticed by a sync, and counted apart from open and archived cards."""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from treeeeeeeeeeeello import query, report
from treeeeeeeeeeeello.client import TrelloError
from treeeeeeeeeeeello.config import (
    OTHER_BOARDS,
    AppConfig,
    WorkspaceConfig,
    load_config,
)
from treeeeeeeeeeeello.local import LocalLayer, ensure_layer, layer_is_current
from treeeeeeeeeeeello.plugins import cards as plugin_cards
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.sync import WorkspaceSync
from treeeeeeeeeeeello.web import views

from .conftest import WebServer
from .test_report import every_metric, seed


@pytest.fixture
def store(tmp_path: Path):
    """The report seed: board b3 is closed and holds the open card c8."""
    s = Store(tmp_path / "store.sqlite3")
    LocalLayer(s.conn, actor="test")
    seed(s.conn)
    s.conn.commit()
    yield s
    s.conn.close()


def ids(rows: list[dict[str, Any]]) -> set[str]:
    return {r["id"] for r in rows}


def test_cards_on_a_closed_board_are_neither_open_nor_archived(store) -> None:
    conn = store.conn
    for load in (
        lambda status: plugin_cards.load(conn, status=status),
        lambda status: query.cards(conn, status=status),
    ):
        assert "c8" not in ids(load("open")) | ids(load("archived"))
        assert ids(load("closed-board")) == {"c8"}
        assert ids(load("all")) == ids(load("open")) | ids(load("archived")) | {"c8"}
    assert "X" not in {row["name"] for row in query.lists(conn)}


def test_closed_boards_have_their_own_report(store) -> None:
    conn = store.conn
    sc = report.scope(conn)
    data = report.build(conn, sc)
    assert data["totals"]["open"] == 6 and data["totals"]["archived"] == 1
    assert data["closed_boards"] == {"boards": 1, "cards": 1}
    closed = report.scope(conn, closed=True)
    data = report.build(conn, closed)
    assert data["totals"]["boards"] == 1 and data["totals"]["open"] == 1
    assert data["closed_boards"] is None and closed.params() == {"closed": "1"}
    for metric, shown in every_metric(data):
        assert len(report.cards(conn, closed.board_ids, metric)) == shown, metric
    assert report.scope(conn, board="b3").label == "closed board Old"


def test_a_closed_board_still_shows_its_cards_on_its_own_page(store) -> None:
    columns = views.board_columns(store.conn, "b3", views.BoardFilters())
    assert [c["id"] for lst in columns for c in lst["cards"]] == ["c8"]


def test_older_views_are_replaced(store, tmp_path: Path) -> None:
    conn = store.conn
    assert layer_is_current(conn)
    conn.execute("DROP VIEW eff_check_items")
    conn.execute("CREATE VIEW eff_check_items AS SELECT 1 AS id")
    conn.commit()
    assert not layer_is_current(conn)
    ensure_layer(tmp_path / "store.sqlite3")
    assert layer_is_current(conn)


def test_pages(web_server: WebServer) -> None:
    s = Store(AppConfig(path=None, data_dir=web_server.data_dir).db_path)
    seed(s.conn)
    s.conn.commit()
    s.conn.close()
    assert "1 cards on 1 closed board," in web_server.get("/report").text
    page = web_server.get("/report?closed=1")
    assert page.status_code == 200 and "Closed boards only" in page.text
    assert "metric=status%3Aopen&amp;closed=1" in page.text
    listed = web_server.get("/report/cards?metric=status:open&closed=1").text
    assert "card c8" in listed and "card c1" not in listed
    assert "closed board" in web_server.get("/b/b3").text
    assert "1 closed board not shown" in web_server.get("/").text


# --- sync ------------------------------------------------------------------------


class FakeTrello:
    """One workspace of boards with a card each; counts what is fetched."""

    def __init__(self) -> None:
        self.observer: Any = None
        self.request_count = 0
        self.limiter = SimpleNamespace(total_waited_s=0.0)
        self.boards = {b: self._board(b) for b in ("A", "B")}
        self.fetched: list[str] = []
        self.elsewhere: dict[str, dict] = {}

    @staticmethod
    def _board(name: str) -> dict[str, Any]:
        return {
            "id": f"board{name}",
            "name": name,
            "closed": False,
            "dateLastActivity": "2026-01-01T00:00:00.000Z",
            "idOrganization": "org",
        }

    def organization(self, _org: str) -> dict[str, Any]:
        return {"id": "org", "name": "org", "displayName": "Org"}

    def organization_boards(self, _org: str, include_closed: bool) -> list[dict]:
        return [
            copy.deepcopy(b)
            for b in self.boards.values()
            if include_closed or not b["closed"]
        ]

    def board_state(self, board_id: str) -> dict[str, Any]:
        if board_id in self.elsewhere:
            return self.elsewhere[board_id]
        raise TrelloError(404, f"/boards/{board_id}", "not found")

    def board_snapshot(self, board_id: str) -> dict[str, Any]:
        self.fetched.append(board_id)
        board = next(b for b in self.boards.values() if b["id"] == board_id)
        lists = [{"id": f"list{board_id}", "idBoard": board_id, "name": "L", "pos": 1}]
        return {**copy.deepcopy(board), "lists": lists}

    def board_cards(self, board_id: str) -> list[dict]:
        return [
            {
                "id": f"card{board_id}",
                "idBoard": board_id,
                "idList": f"list{board_id}",
                "name": "c",
                "closed": False,
                "pos": 1,
            }
        ]

    def board_actions(self, _board_id: str, since: str | None = None):
        return iter(())


@pytest.fixture
def trello(tmp_path: Path):
    fake = FakeTrello()
    s = Store(tmp_path / "sync.sqlite3")
    LocalLayer(s.conn)

    def sync(include_closed: bool = True, selectors: tuple[str, ...] = ()):
        fake.fetched.clear()
        ws = WorkspaceConfig("w", "org", include_closed_boards=include_closed)
        config = AppConfig(path=None, data_dir=tmp_path)
        return WorkspaceSync(fake, s, config, ws).run(board_selectors=selectors)  # type: ignore[arg-type]

    def state(board: str) -> tuple[int, int]:
        row = s.conn.execute(
            "SELECT closed, deleted FROM boards WHERE id = ?", (f"board{board}",)
        ).fetchone()
        return tuple(row) if row else (-1, -1)

    yield SimpleNamespace(fake=fake, sync=sync, state=state, store=s)
    s.conn.close()


def open_cards(t) -> set[str]:
    return ids(plugin_cards.load(t.store.conn))


@pytest.mark.parametrize("include_closed", [True, False])
def test_closing_and_reopening_a_mirrored_board(trello, include_closed: bool) -> None:
    trello.sync(include_closed)
    assert open_cards(trello) == {"cardboardA", "cardboardB"}
    trello.fake.boards["B"]["closed"] = True  # its last activity stays the same
    trello.sync(include_closed)
    assert trello.state("B") == (1, 0) and open_cards(trello) == {"cardboardA"}
    assert trello.fake.fetched == (["boardB"] if include_closed else [])
    assert not trello.sync(include_closed).versions_added  # and then nothing more
    assert trello.fake.fetched == []
    trello.fake.boards["B"]["closed"] = False
    trello.sync(include_closed)
    assert trello.state("B") == (0, 0) and "cardboardB" in open_cards(trello)


def test_closed_boards_are_mirrored_unless_turned_off(trello) -> None:
    trello.fake.boards["B"]["closed"] = True
    trello.sync(include_closed=False)
    assert trello.state("B") == (-1, -1)
    trello.sync()
    assert trello.state("B") == (1, 0)
    assert ids(plugin_cards.load(trello.store.conn, status="closed-board")) == {
        "cardboardB"
    }


def test_a_deleted_board_keeps_its_history_and_can_come_back(trello) -> None:
    trello.sync()
    gone = trello.fake.boards.pop("B")
    assert not trello.sync(selectors=("A",)).tombstones  # a partial sync doesn't judge
    assert trello.state("B") == (0, 0)
    assert trello.sync().tombstones == 1
    assert trello.state("B")[1] == 1 and open_cards(trello) == {"cardboardA"}
    versions = trello.store.conn.execute(
        "SELECT count(*) FROM object_versions WHERE id = 'boardB'"
    ).fetchone()[0]
    assert versions == 2
    trello.fake.boards["B"] = gone
    trello.sync()
    assert trello.state("B") == (0, 0) and "cardboardB" in open_cards(trello)


def test_a_board_moved_to_another_workspace_is_not_deleted(trello) -> None:
    trello.sync()
    moved = trello.fake.boards.pop("B")
    trello.fake.elsewhere["boardB"] = {**moved, "idOrganization": "other"}
    trello.sync()
    assert trello.state("B") == (0, 0)
    workspace = trello.store.conn.execute(
        "SELECT workspace_id FROM boards WHERE id = 'boardB'"
    ).fetchone()[0]
    assert workspace == "other"


def test_an_unreachable_board_is_left_alone(trello, monkeypatch) -> None:
    trello.sync()
    trello.fake.boards.pop("B")

    def refuse(board_id: str) -> dict:
        raise TrelloError(401, board_id, "unauthorized")

    monkeypatch.setattr(trello.fake, "board_state", refuse)
    trello.sync()
    assert trello.state("B") == (0, 0)


# --- boards outside every workspace ----------------------------------------------


@pytest.fixture
def outside(trello, tmp_path: Path):
    """The pass over boards that are in none of the token's workspaces."""
    fake = trello.fake
    fake.my_organizations = lambda: [{"id": "org"}]
    fake.boards["B"]["idOrganization"] = None
    fake.boards["C"] = {**fake._board("C"), "idOrganization": "someone-else"}
    fake.my_boards = lambda: [copy.deepcopy(b) for b in fake.boards.values()]
    ws = WorkspaceConfig("other-boards", "", outside=True)
    config = AppConfig(path=None, data_dir=tmp_path)
    trello.sync = lambda: WorkspaceSync(fake, trello.store, config, ws).run()
    return trello


def test_boards_outside_the_workspaces_are_mirrored(outside) -> None:
    assert outside.sync().boards_fetched == 2
    assert outside.state("A") == (-1, -1)  # its own workspace's sync brings it
    assert open_cards(outside) == {"cardboardB", "cardboardC"}
    assert not outside.sync().versions_added
    names = [
        w["display_name"] for w in views.workspaces_with_boards(outside.store.conn)
    ]
    assert names == ["Other"]


def test_a_board_that_refuses_us_does_not_stop_the_rest(outside, monkeypatch) -> None:
    snapshot = outside.fake.board_snapshot

    def refuse(board_id: str) -> dict:
        if board_id == "boardB":
            raise TrelloError(403, board_id, "forbidden")
        return snapshot(board_id)

    monkeypatch.setattr(outside.fake, "board_snapshot", refuse)
    assert outside.sync().boards_fetched == 1
    assert open_cards(outside) == {"cardboardC"}


def test_other_boards_are_on_unless_turned_off(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    workspace = '[workspaces.mine]\norganization = "me"\n'
    path.write_text(workspace)
    config = load_config(path)
    assert list(config.workspaces) == ["mine", OTHER_BOARDS]
    assert config.workspaces[OTHER_BOARDS].outside
    path.write_text(f"[settings]\nother_boards = false\n{workspace}")
    assert list(load_config(path).workspaces) == ["mine"]
    path.write_text("")
    assert not load_config(path).workspaces
