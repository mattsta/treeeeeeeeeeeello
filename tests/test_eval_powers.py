"""Evaluation in the terminal and on the web: queries, blind grading, honest metrics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from treeeeeeeeeeeello.commands import eval as eval_command
from treeeeeeeeeeeello.plugins import evaluation

from .test_synth_powers import World

STRATEGIES = ["tiny/T0", "bm25/T3"]


@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    for text in ("garden tools", "soup recipes", "old paperwork"):
        evaluation.add_query(w.conn, text)
    w.conn.execute(
        "INSERT INTO eval_runs (id, started_at, finished_at, strategies, depth, coverage)"
        " VALUES (1, '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', ?, 2, '{}')",
        (json.dumps(STRATEGIES),),
    )
    w.conn.executemany(
        "INSERT INTO eval_results (run_id, strategy, query_id, rank, card_id, score) VALUES (1, ?, ?, ?, ?, 0.5)",
        [
            ("tiny/T0", 1, 1, "c1"),
            ("tiny/T0", 1, 2, "c2"),
            ("bm25/T3", 1, 1, "c3"),
            ("bm25/T3", 1, 2, "c1"),
            ("tiny/T0", 2, 1, "c4"),
        ],
    )
    w.conn.commit()
    yield w
    w.conn.close()


def grades(world: World) -> dict[tuple[int, str], int]:
    return evaluation.judgments(world.conn)


def test_queries_are_added_listed_and_retired(world: World) -> None:
    world.cli("eval", "add", "bicycle repair")
    rows = {r["query"]: r for r in world.json("eval", "queries")}
    assert rows["garden tools"]["pooled"] == 3
    assert rows["bicycle repair"]["state"].startswith("not ranked yet")
    world.cli("eval", "judge", "1", "C1xx", "2")
    world.cli("eval", "retire", "Garden Tools")
    assert "garden tools" not in {r["query"] for r in world.json("eval", "queries")}
    assert world.json("eval", "queries", "--retired")[0]["graded"] == 1
    assert world.json("eval", "progress")["next_query"] == 2  # never a retired one
    assert world.json("eval", "metrics")[0]["queries"] == 0
    world.cli("eval", "add", "garden tools")  # adding it again brings it back
    assert world.json("eval", "metrics")[0]["queries"] == 1
    assert world.cli("eval", "retire", "nope", ok=False)


def test_candidates_are_blind(world: World) -> None:
    rows = world.json("eval", "candidates", "1")
    assert {r["card_id"] for r in rows} == {"c1", "c2", "c3"}
    text = json.dumps(rows) + world.cli("eval", "candidates", "1").output
    assert not any(word in text for word in ("bm25", "tiny", "rank", "score"))


def test_judging_in_scripts(world: World) -> None:
    world.cli("eval", "judge", "garden tools", "C1xx", "1")
    world.cli("eval", "judge", "1", "C1xx", "2")
    assert grades(world) == {(1, "c1"): 2}
    world.cli("eval", "judge", "1", "C1xx", "3", ok=False)
    world.cli("eval", "judge", "99", "C1xx", "1", ok=False)
    assert "from a terminal" in world.cli("eval", "grade", ok=False).output


def test_grading_by_key_saves_at_once(world: World, capsys) -> None:
    items = evaluation.to_grade(world.conn, 1)
    assert len(items) == 4
    order = [i["card_id"] for i in items]
    seen: list[dict] = []
    keys = iter(["2", "s", "x", "0", "b", "1", "q"])

    def read_key() -> str:
        seen.append(grades(world))
        return next(keys)

    assert eval_command.grade_all(world.conn, items, read_key) == 2
    assert seen[1] == {(1, order[0]): 2}  # stored before the next key is read
    assert grades(world) == {(1, order[0]): 2, (1, order[2]): 1}  # b: graded again
    shown = capsys.readouterr().out
    assert "garden tools" in shown and "bm25" not in shown and "tiny" not in shown
    left = [i["card_id"] for i in evaluation.to_grade(world.conn, 1)]
    assert order[1] in left and len(left) == 2


def test_ctrl_c_keeps_the_grades(world: World) -> None:
    items = evaluation.to_grade(world.conn, 1)
    pressed = iter(["1"])

    def read_key() -> str:
        for key in pressed:
            return key
        raise KeyboardInterrupt

    assert eval_command.grade_all(world.conn, items, read_key) == 1
    assert len(grades(world)) == 1


def test_metrics_say_what_they_rest_on(world: World) -> None:
    evaluation.judge(world.conn, 1, "c1", 2)
    evaluation.judge(world.conn, 1, "c3", 0)
    evaluation.judge(world.conn, 3, "c5", 2)  # not ranked in this run: not scored
    best, other = world.json("eval", "metrics")
    assert (best["strategy"], best["ndcg@10"], best["mrr"]) == ("tiny/T0", 1.0, 1.0)
    assert (other["strategy"], other["mrr"]) == ("bm25/T3", 0.5)
    assert (best["queries"], best["queries_in_run"]) == (1, 2)
    note = evaluation.basis(world.conn, 1)["note"]
    assert note.startswith("Based on 1 of 2 queries") and "2 of 4 pooled" in note
    assert "hints, not results" in note
    assert "Based on 1 of 2" in world.cli("eval", "metrics").output
    rows = world.json("eval", "metrics", "--query", "garden tools")
    assert {r["strategy"]: r["rr"] for r in rows} == {"tiny/T0": 1.0, "bm25/T3": 0.5}


def test_the_web_page_does_the_same(world: World) -> None:
    web = world.web()
    evaluation.judge(world.conn, 1, "c1", 2)
    page = web.get("/eval").text
    assert "Based on 1 of 2 queries" in page and "few grades" in page
    assert "bm25/T3" in web.get("/eval/1/metrics").text
    assert "No metrics yet" in web.get("/eval/2/metrics").text
    assert web.post("/eval/2/retire").status_code == 204
    assert web.get("/eval/2").status_code == 404
    assert "Use again" in web.get("/eval").text
    assert web.post("/eval/2/retire", data={"retired": "false"}).status_code == 204
    assert web.get("/eval/2").status_code == 200
    assert web.post("/eval/99/retire").status_code == 404
    bad = web.post("/eval/1/judge", data={"card_id": "c1", "grade": 7})
    assert bad.status_code == 400
    assert web.post("/eval/queries", data={"text": " "}).status_code == 400
    locked = world.web(read_only=True).get("/eval").text
    assert "Retire" not in locked and "Add query" not in locked


def test_a_store_without_queries_can_be_seeded_from_the_page(tmp_path: Path) -> None:
    w = World(tmp_path)
    web = w.web()
    assert "Add the starter queries" in web.get("/eval").text
    assert web.post("/eval/seed").status_code == 204
    page = web.get("/eval").text
    assert "Start a new eval run" in page and "Add the starter queries" not in page
    w.conn.close()
