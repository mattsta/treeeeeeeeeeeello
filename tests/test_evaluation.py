"""Grading progress: what is pooled, what is graded, which query comes next."""

from __future__ import annotations

from pathlib import Path

import pytest

from treeeeeeeeeeeello import resources
from treeeeeeeeeeeello.embedding.profiles import EmbeddingProfile
from treeeeeeeeeeeello.embedding.server import ServerError
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.plugins import evaluation
from treeeeeeeeeeeello.store import Store

from .conftest import free_port
from .test_report import seed


def test_progress_and_next_query(tmp_path: Path) -> None:
    conn = Store(tmp_path / "store.sqlite3").conn
    conn.executemany(
        "INSERT INTO eval_queries (id, text, created_at) VALUES (?, ?, 'now')",
        [(1, "one"), (2, "two"), (3, "three")],
    )
    conn.execute(
        "INSERT INTO eval_runs (id, started_at, finished_at, strategies, depth) VALUES (1, 'a', 'b', '[]', 2)"
    )
    results = [
        ("s1", 1, 1, "a"),
        ("s1", 1, 2, "b"),
        ("s2", 1, 1, "b"),  # query 1 pools a, b
        ("s1", 2, 1, "c"),  # query 2 pools c
        ("s1", 3, 1, "d"),
        ("s2", 3, 1, "e"),
    ]  # query 3 pools d, e
    conn.executemany(
        "INSERT INTO eval_results (run_id, strategy, query_id, rank, card_id, score) VALUES (1, ?, ?, ?, ?, 0)",
        results,
    )
    evaluation.judge(conn, 1, "a", 2)
    evaluation.judge(conn, 1, "b", 0)
    evaluation.judge(conn, 3, "d", 1)
    evaluation.judge(conn, 3, "d", 2)  # regrading does not count twice

    assert evaluation.progress(conn, 1) == {
        1: {"pooled": 2, "judged": 2},
        2: {"pooled": 1, "judged": 0},
        3: {"pooled": 2, "judged": 1},
    }
    assert evaluation.next_to_judge(conn, 1) == 2
    assert evaluation.next_to_judge(conn, 1, after=2) == 3
    assert evaluation.next_to_judge(conn, 1, after=3) == 2  # wraps around
    for card, query in (("c", 2), ("e", 3)):
        evaluation.judge(conn, query, card, 0)
    assert evaluation.next_to_judge(conn, 1) is None


def test_a_run_without_a_model_server_fails(tmp_path: Path, monkeypatch) -> None:
    """A model whose server can't start fails the run; it is never left out quietly."""
    conn = Store(tmp_path / "store.sqlite3").conn
    LocalLayer(conn, actor="test")
    seed(conn)
    conn.execute(
        "INSERT INTO eval_queries (id, text, created_at) VALUES (1, 'one', 'now')"
    )
    gguf = tmp_path / "m.gguf"
    gguf.write_bytes(b"x")
    profile = EmbeddingProfile("m", gguf, "r", free_port(), 512, data_dir=tmp_path)
    full = resources.Memory(100, 0, "normal")
    monkeypatch.setattr(resources, "memory", lambda: full)
    with pytest.raises(ServerError, match="must stay free"):
        evaluation.run(conn, [profile], ["T0"], 5)
    assert evaluation.latest_run(conn) is None
