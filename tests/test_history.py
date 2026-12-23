"""Version history: field diffs, deletions and returns, what changed lately, on both front ends."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path

import pytest

from treeeeeeeeeeeello import history, query
from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer, cli

STEPS = "Steps:\n" + "\n".join(f"{i}. do thing {i}" for i in range(1, 20))
EVIL = "<script>alert('x')</script>"


def board(name: str = "Kitchen") -> dict:
    return {"id": "b1", "name": name, "closed": False, "prefs": {"background": "blue"}}


def card(**fields) -> dict:
    base = {
        "id": "c1",
        "name": "Fix the tap",
        "desc": STEPS,
        "closed": False,
        "idBoard": "b1",
        "idList": "l1",
        "idLabels": [],
        "pos": 1,
        "dateLastActivity": "2026-01-01T00:00:00Z",
    }
    return base | fields


def fill(store: Store) -> dict[str, int]:
    """Three runs: everything appears; the card moves, is edited and then vanishes; it returns."""
    seqs = {}
    runs = [store.start_run("home", "full")]

    def record(name: str, kind: str, raw: dict, **kw) -> None:
        on = None if kind == "member" else "b1"
        with store.transaction():
            seqs[name] = store.record(kind, raw, runs[-1], on, **kw).seq

    record("board", "board", board())
    for lid, name in (("l1", "To do"), ("l2", "Done")):
        record(lid, "list", {"id": lid, "idBoard": "b1", "name": name, "closed": False})
    record("member", "member", {"id": "m1", "username": "ada", "fullName": "Ada L"})
    record("created", "card", card())
    store.finish_run(runs[-1], "ok", versions_added=5)
    runs.append(store.start_run("home", "incremental"))
    edited = card(
        name=EVIL,
        idList="l2",
        desc=STEPS.replace("do thing 9", "do the thing 9") + "\n" + EVIL,
        dateLastActivity="2026-02-01T00:00:00Z",
    )
    record("edited", "card", edited)
    record("deleted", "card", edited, deleted=True)
    store.finish_run(runs[-1], "ok", versions_added=2, tombstones=1)
    runs.append(store.start_run("import:acme", "full"))
    record("returned", "card", edited)
    store.finish_run(runs[-1], "ok", versions_added=1)
    return seqs


@pytest.fixture
def store(tmp_path: Path):
    with Store(AppConfig(path=None, data_dir=tmp_path).db_path) as store:
        LocalLayer(store.conn, actor="test")
        yield store


def by_field(changes: list[dict]) -> dict[str, dict]:
    return {c["field"]: c for c in changes}


def test_nested_objects_and_lists_are_compared_piece_by_piece() -> None:
    before = {
        "prefs": {"background": "blue", "voting": "off"},
        "checkItems": [
            {"id": "i1", "state": "incomplete"},
            {"id": "i2", "state": "incomplete"},
        ],
        "idLabels": ["x", "y"],
        "dateLastView": "2026-01-01",
        "gone": 1,
    }
    after = {
        "prefs": {"background": "red", "voting": "off"},
        "checkItems": [{"id": "i1", "state": "complete"}, {"id": "i3", "state": "new"}],
        "idLabels": ["y", "x"],  # the same set: not a change
        "dateLastView": "2026-02-02",  # looking at a board is not a change
        "new": None,
    }
    changes = by_field(history.diff(before, after))
    assert {k: c["change"] for k, c in changes.items()} == {
        "prefs.background": "changed",
        "checkItems[i1].state": "changed",
        "checkItems[i2]": "removed",
        "checkItems[i3]": "added",
        "gone": "removed",
        "new": "added",
    }
    named = {"checkItems": [{"id": "i1", "name": "Buy tape", "state": "done"}]}
    (ticked,) = history.diff(
        {"checkItems": [{"id": "i1", "name": "Buy tape", "state": "open"}]}, named
    )
    assert ticked["label"] == "checkItems[Buy tape].state"
    assert history.diff(before, before) == []
    swapped = history.diff(
        {"a": [{"id": "1"}, {"id": "2"}]}, {"a": [{"id": "2"}, {"id": "1"}]}
    )
    assert [c["field"] for c in swapped] == ["a (order)"]


def test_text_diffs_show_the_words_that_differ_and_skip_the_rest() -> None:
    lines = history.text_diff(STEPS, STEPS.replace("do thing 9", "do that thing 9"))
    assert [ln["op"] for ln in lines] == ["…", *"   ", "-", "+", *"   ", "…"]
    added = next(ln for ln in lines if ln["op"] == "+")
    assert "".join(t for t, _ in added["parts"]) == "9. do that thing 9"
    assert "that" in "".join(t for t, differs in added["parts"] if differs)
    assert "9. do" not in "".join(t for t, differs in added["parts"] if differs)
    assert [ln["op"] for ln in history.text_diff(None, "a\nb")] == ["+", "+"]
    huge = history.text_diff("a\n" * history.MAX_DIFF_CHARS, "b")
    assert len(huge) == 1 and "too long" in huge[0]["parts"][0][0]
    endings = history.text_diff("a\r\nb", "a\nb")
    assert "line endings" in endings[0]["parts"][0][0]


def test_a_card_that_changes_vanishes_and_returns(store: Store) -> None:
    seqs = fill(store)
    page = history.versions(store.conn, "card", "c1")
    assert [v["event"] for v in page["versions"]] == [
        "reappeared",
        "deleted",
        "changed",
        "created",
    ]
    assert page["versions"][0]["run"] == "import of acme"
    edit = by_field(page["versions"][2]["changes"])
    assert set(edit) == {"name", "desc", "idList", "dateLastActivity"}
    assert edit["idList"]["names"] == {"l1": "To do", "l2": "Done"}
    assert page["versions"][2]["changes"][-1]["field"] == "dateLastActivity"
    # Deleting and returning change nothing in the content itself.
    assert page["versions"][0]["changes"] == page["versions"][1]["changes"] == []

    first = history.versions(store.conn, "card", "c1", limit=3)
    rest = history.versions(store.conn, "card", "c1", before=first["next"], limit=3)
    assert first["versions"] + rest["versions"] == page["versions"]
    assert rest["next"] is None

    either_way = [
        history.compare(store.conn, "card", "c1", a, b)
        for a, b in (
            (seqs["created"], seqs["returned"]),
            (seqs["returned"], seqs["created"]),
        )
    ]
    assert either_way[0] == either_way[1]
    assert set(by_field(either_way[0]["changes"])) == set(edit)
    with pytest.raises(LookupError):  # a version of some other object
        history.compare(store.conn, "card", "c1", seqs["board"], seqs["returned"])
    with pytest.raises(LookupError):
        history.versions(store.conn, "card", "nope")


def test_deleted_objects_can_still_be_named(store: Store) -> None:
    fill(store)
    with store.transaction():
        store.record("card", card(id="c2"), 1, "b1")
        store.record("card", card(id="c2"), 1, "b1", deleted=True)
    assert history.resolve(store.conn, "card", "c2") == "c2"
    assert history.resolve(store.conn, "list", "Done") == "l2"
    with pytest.raises(LookupError):
        history.resolve(store.conn, "card", "never seen")


def test_recent_filters_and_pages(store: Store) -> None:
    seqs = fill(store)
    everything = history.recent(store.conn)["versions"]
    assert [v["seq"] for v in everything] == sorted(seqs.values(), reverse=True)
    assert everything[0]["board"] == "Kitchen"

    def found(**filters) -> set[int]:
        return {v["seq"] for v in history.recent(store.conn, **filters)["versions"]}

    assert found(run_id=2) == {seqs["edited"], seqs["deleted"]}
    assert found(kind="list") == {seqs["l1"], seqs["l2"]}
    assert found(board_id="b1") == set(seqs.values()) - {seqs["member"]}
    assert found(board_id="b1", kind="card", run_id=3) == {seqs["returned"]}
    assert found(kind="label") == set()
    pages, before = [], None
    while True:
        page = history.recent(store.conn, before=before, limit=3)
        pages += [v["seq"] for v in page["versions"]]
        if (before := page["next"]) is None:
            break
    assert pages == sorted(seqs.values(), reverse=True)
    summary = history.run_summary(store.conn, 2)
    assert summary["kinds"] == [{"kind": "card", "versions": 2, "deleted": 1}]


def bulk(conn: sqlite3.Connection, count: int) -> None:
    """`count` versions in runs of 1,000, on 20 boards, 2 kB each."""
    conn.executemany(
        "INSERT INTO sync_runs (id, workspace, mode, started_at, status)"
        " VALUES (?, 'home', 'incremental', '2026-01-01T00:00:00Z', 'ok')",
        [(i,) for i in range(1, count // 1000 + 1)],
    )
    kinds = ("card", "action", "action", "checklist")
    conn.executemany(
        "INSERT INTO object_versions (kind, id, board_id, sync_run_id, observed_at, content_hash, raw)"
        " VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z', ?, ?)",
        (
            (
                "label" if i == 0 else kinds[i % 4],
                f"o{i % (count // 3)}",
                f"b{i % 20}",
                i // 1000 + 1,
                str(i),
                json.dumps({"id": f"o{i}", "name": f"thing {i}", "desc": "x" * 2000}),
            )
            for i in range(count)
        ),
    )
    conn.commit()


def test_recent_stays_fast_with_a_long_ledger(store: Store) -> None:
    """Each filter walks an index (or seq order) and reads whole versions only for its page."""
    bulk(store.conn, 40_000)
    statements: list[str] = []
    slowest = {}
    for filters in (
        {},
        {"kind": "action"},
        {"kind": "label"},  # one version, the oldest of all
        {"board_id": "b3"},
        {"board_id": "b4", "kind": "card"},
        {"run_id": 1},  # the oldest run: everything newer is passed over
        {"run_id": 40, "kind": "card"},
        {"before": 20_000},
    ):
        store.conn.set_trace_callback(statements.append)
        start = time.perf_counter()
        page = history.recent(store.conn, **filters)
        slowest[str(filters)] = round((time.perf_counter() - start) * 1000, 1)
        assert page["versions"], filters
        store.conn.set_trace_callback(None)
    print(slowest)  # shown by pytest -s, to judge whether an index is worth adding
    assert max(slowest.values()) < 2000, (
        slowest
    )  # generous: many suites share a machine
    plans = {
        sql: " ".join(r[3] for r in store.conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
        for sql in statements
        if sql.startswith("SELECT")
    }
    for sql, plan in plans.items():
        if "sync_run_id =" in sql or "FROM boards" in sql or "INDEXED BY" in sql:
            continue
        assert "SCAN v" not in plan and "SCAN p" not in plan, (sql, plan)
        assert "TEMP B-TREE" not in plan, (sql, plan)
    walked = [p for s, p in plans.items() if "INDEXED BY" in s]
    assert walked and all("COVERING INDEX" in p for p in walked), walked


# ------------------------------------------------------------------ front ends


@pytest.fixture
def served(web_server: WebServer):
    with Store(AppConfig(path=None, data_dir=web_server.data_dir).db_path) as store:
        LocalLayer(store.conn, actor="test")
        yield web_server, fill(store)


def test_the_history_page(served) -> None:
    web, seqs = served
    page = web.get("/history/card/c1")
    assert page.status_code == 200
    for event in ("created", "changed", "deleted", "reappeared"):
        assert re.search(rf'class="badge[^"]*"[^>]*>{event}<', page.text), event
    assert EVIL not in page.text and "&lt;script&gt;" in page.text
    assert "To do" in page.text and 'href="/changes?run=2"' in page.text
    assert '<div class="hist-line ins">' in page.text

    both = web.get(f"/history/card/c1?a={seqs['created']}&b={seqs['returned']}").text
    assert 'id="compared"' in both and "To do" in both
    assert web.get(f"/history/card/c1?a={seqs['board']}").status_code == 404
    assert web.get("/history/card/c1?a=x").status_code == 400
    assert web.get("/history/card/nope").status_code == 404
    raw = web.get(f"/history/version/{seqs['edited']}/raw").text
    assert EVIL not in raw and "&lt;script&gt;" in raw
    for kind, object_id in (("board", "b1"), ("list", "l1"), ("member", "m1")):
        assert web.get(f"/history/{kind}/{object_id}").status_code == 200


def test_what_changed_and_the_links_into_it(served) -> None:
    web, seqs = served
    page = web.get("/changes").text
    assert page.count('href="/history/') == 2 * len(seqs)
    assert EVIL not in page
    run = web.get("/changes?run=2&kind=&board=&before=")
    assert run.status_code == 200 and "incremental sync of home" in run.text
    assert "1 deleted" in run.text and f"#v{seqs['created']}" not in run.text
    assert web.get("/changes?run=99").status_code == 404
    assert web.get("/changes?kind=nope").status_code == 400
    assert web.get("/changes?run=1x").status_code == 400
    assert 'href="/history/card/c1"' in web.get("/c/c1").text
    on_board = web.get("/b/b1").text
    assert "/changes?board=b1" in on_board
    of_board = web.get("/changes?board=b1").text
    assert "/history/board/b1" in of_board and "/exports?what=board:b1" in of_board
    assert 'href="/changes?run=2"' in web.get("/audit").text


def test_the_command_line_gives_the_same_diffs(served) -> None:
    web, seqs = served
    options = {"config": web.config, "data_dir": web.data_dir}

    def run(*args: str):
        return cli(*args, **options)

    plain = json.loads(run("history", "card", "c1", "--json").stdout)
    assert [v["seq"] for v in plain] == sorted(
        seqs[k] for k in ("created", "edited", "deleted", "returned")
    )
    assert set(plain[0]) == {"seq", "observed_at", "deleted", "sync_run_id", "changed"}

    entries = json.loads(run("history", "card", "c1", "--diff", "--json").stdout)
    assert [e["event"] for e in entries] == [
        "created",
        "changed",
        "deleted",
        "reappeared",
    ]
    shown = run("history", "card", "c1", "--diff").stdout
    assert "To do → Done" in shown and "+ 9. do the thing 9" in shown
    assert EVIL in shown  # a terminal shows it as it is
    pair = [str(seqs["created"]), str(seqs["returned"])]
    compared = json.loads(
        run("history", "card", "c1", "--diff", *pair, "--json").stdout
    )
    assert compared["changes"] == entries[1]["changes"]
    one = json.loads(run("history", "card", "c1", "--diff", pair[1], "--json").stdout)
    assert one["changes"] == [] and one["from"]["deleted"] is True
    raw = json.loads(run("history", "card", "c1", "--raw", str(seqs["edited"])).stdout)
    assert raw["name"] == EVIL
    assert run("history", "card", "c1", *pair).returncode == 1  # versions need --diff
    assert run("history", "card", "nope", "--diff").returncode == 1

    changes = json.loads(run("changes", "--run", "2", "--json").stdout)
    assert [v["seq"] for v in changes["versions"]] == [seqs["deleted"], seqs["edited"]]
    listed = run("changes", "--kind", "list", "--board", "Kitchen", "--limit", "1")
    assert "--before" in listed.stdout
    assert run("changes", "--kind", "nope").returncode == 1


def test_query_history_is_unchanged(store: Store) -> None:
    fill(store)
    assert [v["changed"] for v in query.history(store.conn, "card", "c1")][1:] == [
        ["dateLastActivity", "desc", "idList", "name"],
        [],
        [],
    ]
