"""The demo colony: its files are consistent, and it builds into a busy, varied store."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from treeeeeeeeeeeello import demo, history, report
from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.interchange import importer
from treeeeeeeeeeeello.plugins import synthetic, topics
from treeeeeeeeeeeello.store import Store

from .conftest import cli


def test_files_are_consistent() -> None:
    assert demo.problems() == []


def test_the_same_moment_gives_the_same_world() -> None:
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert demo.document(now) == demo.document(now)
    assert demo.document(now) != demo.document(now, before=True)


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> AppConfig:
    config = AppConfig(path=None, data_dir=tmp_path_factory.mktemp("demo") / "data")
    demo.build(config)
    return config


def test_the_colony_has_something_of_everything(built: AppConfig) -> None:
    conn = Store(built.db_path).conn
    data = report.build(conn, report.scope(conn))
    totals = data["totals"]
    assert totals["open"] > 400 and totals["archived"] > 10 and totals["local"] == 2
    assert data["closed_boards"] == {"boards": 1, "cards": 19}
    assert all(s["count"] for s in data["stale"][:4]) and data["due"][0]["count"]
    lists = conn.execute(
        "SELECT count(*) FROM lists WHERE board_id = 'moon:colony'"
    ).fetchone()[0]
    assert lists == 30
    versions = history.recent(conn, "card", None, None, None, 50)["versions"]
    assert any(v["event"] == "changed" for v in versions)
    build = synthetic.latest_build(conn, "Storm watch")
    assert build
    placed = synthetic.placements(conn, build["id"])
    assert len(placed) > 10 and sum(bool(p["pinned_from"]) for p in placed) == 2
    late = conn.execute(
        "SELECT count(*) FROM actions WHERE date > strftime('%Y-%m-%dT%H:%M:%SZ')"
    ).fetchone()[0]
    assert not late


def test_importing_it_again_changes_nothing(built: AppConfig) -> None:
    store = Store(built.db_path)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    doc = demo.document(now)
    importer.import_document(store, doc, built.data_dir, demo.HERE)
    again = importer.import_document(store, doc, built.data_dir, demo.HERE)
    assert again["versions_added"] == 0


def test_command_refuses_to_overwrite(tmp_path: Path) -> None:
    options = {"config": tmp_path / "c.toml", "data_dir": tmp_path / "unused"}
    options["config"].write_text('[settings]\ndata_dir = "data"\n')
    made = cli("demo", str(tmp_path / "colony"), **options)
    assert made.returncode == 0 and "3 boards" in made.stdout
    again = cli("demo", str(tmp_path / "colony"), **options)
    assert again.returncode == 1 and "already" in again.stderr
    assert not (tmp_path / "unused").exists()


def test_a_link_names_a_topic_by_its_words_only() -> None:
    texts = ["see [solar storm](/r/TC-466)"] * 3 + ["bread"] * 3
    named = topics.topic_terms(texts, np.array([0, 0, 0, 1, 1, 1]))
    assert {t for t, _ in named[0]} >= {"solar", "storm"}
    assert not any("tc" in t for t, _ in named[0])
