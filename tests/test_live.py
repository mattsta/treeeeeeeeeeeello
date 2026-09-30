"""Live boards (docs/LIVE.md): two real WebSocket clients against the managed server."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from websockets.sync.client import ClientConnection, connect

from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web import live

from .conftest import WebServer
from .test_report import seed


class Peer:
    """One page: a live socket plus its own HTTP identity headers."""

    def __init__(
        self,
        server: WebServer,
        client: str,
        name: str,
        rooms: list[str],
        last_seq: int | None = None,
    ):
        self.server, self.client, self.name = server, client, name
        self._socket = connect(f"ws://127.0.0.1:{server.port}/live", open_timeout=10)
        self.ws: ClientConnection = self._socket.__enter__()
        self.backlog: list[dict] = []  # received but not yet expected
        self.send(
            type="hello",
            client=client,
            user=f"user-{name}",
            name=name,
            rooms=rooms,
            last_seq=last_seq,
        )
        self.welcome = self.expect("welcome")

    def send(self, **message: Any) -> None:
        self.ws.send(json.dumps(message))

    def expect(
        self,
        kind: str,
        where: Callable[[dict], bool] = lambda m: True,
        timeout: float = 5,
    ) -> dict:
        for i, message in enumerate(self.backlog):
            if message["type"] == kind and where(message):
                return self.backlog.pop(i)
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                message = json.loads(self.ws.recv(timeout=left))
            except TimeoutError:
                break
            if message["type"] == kind and where(message):
                return message
            self.backlog.append(message)
        raise AssertionError(f"{self.name}: no {kind!r} message within {timeout}s")

    def post(self, path: str, **form: str):
        return self.server.post(
            path,
            data=form,
            headers={
                "X-Live-Client": self.client,
                "X-Live-Name": self.name,
                "HX-Request": "true",
            },
        )

    def close(self) -> None:
        self._socket.__exit__(None, None, None)


@pytest.fixture
def board(web_server: WebServer) -> Iterator[WebServer]:
    store = Store(AppConfig(path=None, data_dir=web_server.data_dir).db_path)
    LocalLayer(store.conn, actor="test")
    seed(store.conn)
    store.conn.close()
    yield web_server


@pytest.fixture
def peers(board: WebServer) -> Iterator[Callable[..., Peer]]:
    opened: list[Peer] = []

    def open_peer(client: str, name: str, rooms: list[str] | None = None, **kw) -> Peer:
        peer = Peer(
            board, client, name, rooms if rooms is not None else ["board:b1"], **kw
        )
        opened.append(peer)
        return peer

    yield open_peer
    for peer in opened:
        peer.close()


def test_committed_changes_reach_everyone_on_the_board(peers) -> None:
    ada, bo = peers("t-ada", "Ada"), peers("t-bo", "Bo")
    assert (
        bo.post("/c/c2/move", list_id="l2", prev_id="c3", next_id="").status_code == 204
    )
    op = ada.expect("op", lambda m: m["card"] == "c2")
    assert (op["what"], op["list"], op["after"], op["visible"]) == (
        "moved",
        "l2",
        "c3",
        True,
    )
    assert op["by"]["client"] == "t-bo" and op["by"]["name"] == "Bo"
    assert 'id="tile-c2"' in op["tile"] and "card c2" in op["tile"]
    assert op["seq"] > ada.welcome["seq"]


def test_edits_from_other_processes_are_broadcast(peers, board: WebServer) -> None:
    ada = peers("t-ada", "Ada")
    store = Store(AppConfig(path=None, data_dir=board.data_dir).db_path)
    LocalLayer(store.conn, actor="cli", init_schema=False).update(
        "card", "c3", name="renamed from the CLI"
    )
    store.conn.close()
    op = ada.expect("op", lambda m: m["card"] == "c3")
    assert (
        op["what"] == "edited"
        and op["by"]["name"] == "CLI"
        and "renamed from the CLI" in op["tile"]
    )


def test_a_field_being_edited_is_protected(peers) -> None:
    ada, bo = peers("t-ada", "Ada"), peers("t-bo", "Bo")
    ada.send(type="lease", key="card:c1:description", op="acquire")
    lease = bo.expect("lease", lambda m: m["key"] == "card:c1:description")
    assert lease["holder"]["name"] == "Ada"

    refused = bo.post("/c/c1/edit", name="card c1", description="Bo's text")
    assert (
        refused.status_code == 409 and "Ada is editing the description" in refused.text
    )
    assert (
        bo.post("/c/c1/edit", name="Bo renames the title", description="").status_code
        == 200
    )  # other field: fine

    bo.send(type="lease", key="card:c1:description", op="acquire")
    assert bo.expect("denied")["holder"]["name"] == "Ada"

    assert (
        ada.post(
            "/c/c1/edit", name="Bo renames the title", description="Ada's text"
        ).status_code
        == 200
    )
    ada.send(type="lease", key="card:c1:description", op="release")
    assert (
        bo.expect("lease", lambda m: m["key"] == "card:c1:description")["holder"]
        is None
    )
    assert (
        bo.post(
            "/c/c1/edit", name="Bo renames the title", description="Bo's text"
        ).status_code
        == 200
    )


def test_disconnect_releases_leases_at_once(peers) -> None:
    ada, bo = peers("t-ada", "Ada"), peers("t-bo", "Bo")
    ada.send(type="lease", key="card:c1:name", op="acquire")
    bo.expect("lease", lambda m: m["holder"] is not None)
    ada.close()
    assert bo.expect("lease", lambda m: m["key"] == "card:c1:name")["holder"] is None
    assert bo.post("/c/c1/edit", name="free again", description="").status_code == 200


def test_live_drag_is_relayed_and_owns_the_card(peers) -> None:
    ada, bo = peers("t-ada", "Ada"), peers("t-bo", "Bo")
    ada.send(type="drag", card="c2", phase="start", room="board:b1")
    start = bo.expect("drag")
    assert (start["card"], start["phase"], start["by"]["name"]) == (
        "c2",
        "start",
        "Ada",
    )
    assert (
        bo.post("/c/c2/move", list_id="l2", prev_id="", next_id="").status_code == 409
    )

    ada.send(type="drag", card="c2", phase="over", room="board:b1", list="l2", index=1)
    over = bo.expect("drag", lambda m: m["phase"] == "over")
    assert (over["list"], over["index"]) == ("l2", 1)

    assert (
        ada.post("/c/c2/move", list_id="l2", prev_id="c3", next_id="").status_code
        == 204
    )
    ada.send(type="drag", card="c2", phase="end", room="board:b1")
    bo.expect("drag", lambda m: m["phase"] == "end")
    assert bo.expect("op", lambda m: m["card"] == "c2")["list"] == "l2"
    assert bo.expect(
        "lease", lambda m: m["key"] == "card:c2:position" and m["holder"] is None
    )


def test_late_joiners_see_drags_and_leases_in_progress(peers) -> None:
    ada = peers("t-ada", "Ada")
    ada.send(type="lease", key="card:c1:description", op="acquire")
    ada.send(type="drag", card="c2", phase="start", room="board:b1")
    time.sleep(0.2)
    bo = peers("t-bo", "Bo")
    assert (
        bo.expect("lease", lambda m: m["key"] == "card:c1:description")["holder"][
            "name"
        ]
        == "Ada"
    )
    assert bo.expect("drag")["card"] == "c2"


def test_presence_and_open_card(peers) -> None:
    ada = peers("t-ada", "Ada")
    assert [p["name"] for p in ada.expect("peers")["peers"]] == [
        "Ada"
    ]  # the full list, on joining
    bo = peers("t-bo", "Bo")
    assert {p["name"] for p in bo.expect("peers")["peers"]} == {"Ada", "Bo"}
    joined = ada.expect(
        "peers_delta", lambda m: any(p["name"] == "Bo" for p in m["set"])
    )  # others: a delta
    assert joined["gone"] == []
    bo.send(type="view", card="c1")
    viewing = ada.expect(
        "peers_delta", lambda m: any(p["card"] == "c1" for p in m["set"])
    )
    assert (
        viewing["set"] == [next(p for p in viewing["set"] if p["card"] == "c1")]
        and viewing["set"][0]["name"] == "Bo"
    )
    bo.close()
    assert ada.expect("peers_delta", lambda m: m["gone"] == ["t-bo"])


def test_reconnect_replays_what_was_missed(peers) -> None:
    ada = peers("t-ada", "Ada")
    seen = ada.welcome["seq"]
    ada.close()
    bo = peers("t-bo", "Bo")
    assert bo.post("/c/c4/archive").status_code == 200
    bo.expect("op", lambda m: m["card"] == "c4")
    back = peers("t-ada", "Ada", last_seq=seen)
    op = back.expect("op", lambda m: m["card"] == "c4")
    assert op["what"] == "archived" and op["visible"] is False


def test_cursors_and_rooms_are_scoped(peers) -> None:
    ada, bo = peers("t-ada", "Ada"), peers("t-bo", "Bo")
    elsewhere = peers("t-cy", "Cy", rooms=["board:b2"])
    for x in (
        0.1,
        0.2,
        0.25,
    ):  # several moves within one tick: one batched message, latest position
        ada.send(type="cursor", room="board:b1", x=x, y=0.5)
    batch = bo.expect("cursors")
    assert [(c["x"], c["y"], c["by"]["name"]) for c in batch["moves"]] == [
        (0.25, 0.5, "Ada")
    ]
    with pytest.raises(AssertionError):
        elsewhere.expect("cursors", timeout=0.5)


def test_one_op_reaches_a_page_once_even_in_two_rooms(peers) -> None:
    ada = peers("t-ada", "Ada", rooms=["board:b1", "card:c2"])
    bo = peers("t-bo", "Bo")
    bo.post("/c/c2/move", list_id="l2", prev_id="", next_id="")
    first = ada.expect("op", lambda m: m["card"] == "c2")
    with pytest.raises(AssertionError):
        ada.expect("op", lambda m: m["seq"] == first["seq"], timeout=1)


def test_status_endpoint(peers, board: WebServer) -> None:
    peers("t-ada", "Ada").send(type="lease", key="card:c1:name", op="acquire")
    time.sleep(0.2)
    status = board.get("/live/status.json").json()
    assert [c["name"] for c in status["clients"]] == ["Ada"]
    assert status["leases"][0]["key"] == "card:c1:name"


def test_expired_leases_do_not_block(tmp_path) -> None:
    hub = live.Hub(tmp_path / "unused.sqlite3", describe=lambda conn, row: [])
    hub.leases["card:x:name"] = live.Lease(
        "card:x:name", "gone", expires=time.monotonic() - 1
    )
    hub.check(["card:x:name"], "someone-else")  # no Locked raised


def test_bulk_steps_skip_what_they_cannot_touch_and_undo(
    peers, board: WebServer
) -> None:
    ada, bo = peers("t-ada", "Ada"), peers("t-bo", "Bo")
    ada.send(type="drag", card="c2", phase="start", room="board:b1")  # Ada is moving c2
    bo.expect("drag")
    r = board.post(
        "/cards/bulk",
        data={"op": "archive", "cards": ["c1", "c2", "c3", "c7", "nope"]},
        headers={"X-Live-Client": "t-bo", "X-Live-Name": "Bo"},
    ).json()
    assert [d["card"] for d in r["done"]] == ["c1", "c3"]
    reasons = {s["card"]: s["reason"] for s in r["skipped"]}
    assert "Ada is editing this card's position" in reasons["c2"]
    assert reasons["c7"] == "already archived" and "nope" in reasons
    assert {
        ada.expect("op", lambda m, c=c: m["card"] == c)["what"] for c in ("c1", "c3")
    } == {"archived"}

    lists = board.get("/cards/lists.json", params={"cards": ["c1", "c3"]}).json()
    assert lists["board"] == "b1" and [l["id"] for l in lists["lists"]] == ["l1", "l2"]
    assert (
        board.get("/cards/lists.json", params={"cards": ["c1", "c6"]}).json()["board"]
        is None
    )
    moved = board.post(
        "/cards/bulk", data={"op": "move", "cards": ["c4", "c6"], "list_id": "l1"}
    ).json()
    assert [d["card"] for d in moved["done"]] == ["c4"] and "another board" in moved[
        "skipped"
    ][0]["reason"]

    undo = board.post("/cards/bulk/undo", data={"ops": r["ops"]}).json()
    assert sorted(undo["reverted"]) == sorted(r["ops"])
    assert (
        ada.expect("op", lambda m: m["card"] == "c1" and m["what"] == "reverted")[
            "visible"
        ]
        is True
    )
    assert (
        board.post("/cards/bulk", data={"op": "note", "cards": ["c1"]}).status_code
        == 400
    )
