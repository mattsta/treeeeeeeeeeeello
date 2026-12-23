"""The explorer's clustering in the terminal: printed and saved from stored vectors."""

from __future__ import annotations

from pathlib import Path

import pytest

from treeeeeeeeeeeello.plugins import curation, explore, synthetic

from .test_synth_powers import World


@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()


MAP = ("cluster", "map", "--template", "T0", "--method", "kmeans", "--k", "2")


def test_cluster_map_saves_what_it_printed(world: World) -> None:
    shown = world.json(*MAP, "--board", "Alpha")
    assert sorted(c["size"] for c in shown["clusters"]) == [2, 3]
    assert shown["missing"] == 0 and shown["url"].startswith("/explore?profile=tiny&")
    assert "board=b1" in shown["url"]
    world.cli(*MAP, "--board", "Alpha", "--save", "Frozen")
    groups = curation.groups_of(synthetic.latest(world.conn, "Frozen")["toml"])
    assert {frozenset(g["cards"]) for g in groups} == {
        frozenset({"c1", "c2", "c5"}),
        frozenset({"c3", "c4"}),
    }
    assert len(world.json("synth", "show", "Frozen")) == 5
    world.cli(*MAP, "--save", "Moving", "--as", "live")
    live = synthetic.parse("Moving", synthetic.latest(world.conn, "Moving")["toml"])
    assert (live.group_by, live.cluster_method, live.clusters) == (
        "cluster",
        "kmeans",
        2,
    )
    assert world.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 0


def test_cluster_map_says_what_is_wrong(world: World) -> None:
    result = world.cli(*MAP, "--save", "X", "--as", "frozen", ok=False)
    assert "live or snapshot" in result.output
    world.cli("cluster", "map", "--profile", "other", ok=False)


def test_view_url_keeps_every_setting() -> None:
    url = explore.view_url(
        "tiny", {"template": "T0", "boards": ["b1", "b2"], "min_samples": None}
    )
    assert "board=b1&board=b2" in url and "min_samples=&" in url and "k=8" in url
