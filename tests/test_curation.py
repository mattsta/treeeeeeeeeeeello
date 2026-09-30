"""Curating snapshot boards: every step is a new definition version, history reads back in words."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from treeeeeeeeeeeello.plugins import curation, synthetic
from treeeeeeeeeeeello.store import Store

SNAPSHOT = """\
description = "Topics (snapshot)"

[snapshot]
taken_at = "2026-01-01T00:00:00Z"  # when it was taken
profile = "p"
template = "U-mean"

[source]
status = "open"

[layout]
order_by = "original"
group_by = "fixed"

[[layout.groups]]
name = "trading"
cards = ["a", "b", "c"]

[[layout.groups]]
name = "servers"
cards = ["d", "e"]
"""


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    store = Store(tmp_path / "store.sqlite3")
    synthetic.define(store.conn, "Topics", SNAPSHOT)
    return store.conn


def groups(conn: sqlite3.Connection) -> dict[str, list[str]]:
    text = conn.execute(
        "SELECT toml FROM synthetic_definitions ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    return {g["name"]: g["cards"] for g in curation.groups_of(text)}


def test_steps_rewrite_only_the_groups(conn: sqlite3.Connection) -> None:
    curation.apply(conn, "Topics", "rename", group="servers", name="infra")
    curation.apply(conn, "Topics", "move", card="c", to="infra", index=0)
    curation.apply(conn, "Topics", "split", cards=["a"], name="options")
    assert groups(conn) == {
        "trading": ["b"],
        "infra": ["c", "d", "e"],
        "options": ["a"],
    }
    curation.apply(conn, "Topics", "merge", group="options", into="trading")
    assert groups(conn) == {"trading": ["b", "a"], "infra": ["c", "d", "e"]}
    text = conn.execute(
        "SELECT toml FROM synthetic_definitions ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert (
        "# when it was taken" in text and 'group_by = "fixed"' in text
    )  # the rest is kept as written
    synthetic.parse("Topics", text)  # still a valid definition


def test_history_says_what_changed_and_restore_goes_back(
    conn: sqlite3.Connection,
) -> None:
    first = conn.execute("SELECT id FROM synthetic_definitions").fetchone()[0]
    curation.apply(conn, "Topics", "rename", group="servers", name="infra")
    curation.apply(conn, "Topics", "move", card="c", to="infra")
    curation.apply(conn, "Topics", "merge", group="infra", into="trading")
    steps = [h["changes"] for h in curation.history(conn, "Topics")]
    assert steps[0] == ["merged “infra” into “trading”"]
    assert steps[1] == ["moved “c” from “trading” to “infra”"]
    assert steps[2] == ["renamed “servers” to “infra”"]
    assert steps[3][0].startswith("snapshot taken: 2 topics, 5 cards")
    curation.restore(conn, "Topics", first)
    assert groups(conn) == {"trading": ["a", "b", "c"], "servers": ["d", "e"]}


def test_moving_out_and_in_of_every_topic(conn: sqlite3.Connection) -> None:
    curation.apply(conn, "Topics", "move", card="d", to=curation.NEW_SINCE)
    curation.apply(conn, "Topics", "move", card="e", to=curation.NEW_SINCE)
    assert groups(conn) == {"trading": ["a", "b", "c"]}  # an emptied topic disappears
    curation.apply(conn, "Topics", "move", card="z", to="trading", index=1)
    assert groups(conn)["trading"] == ["a", "z", "b", "c"]


@pytest.mark.parametrize(
    "op, args, message",
    [
        ("rename", {"group": "servers", "name": "trading"}, "already a topic"),
        ("rename", {"group": "nope", "name": "x"}, "no topic"),
        ("rename", {"group": "servers", "name": "(mine)"}, "reserved"),
        ("merge", {"group": "servers", "into": "servers"}, "into itself"),
        ("split", {"cards": ["a"], "name": " "}, "needs a name"),
    ],
)
def test_bad_steps_are_refused(
    conn: sqlite3.Connection, op: str, args: dict, message: str
) -> None:
    before = conn.execute("SELECT count(*) FROM synthetic_definitions").fetchone()[0]
    with pytest.raises(curation.CurationError, match=message):
        curation.apply(conn, "Topics", op, **args)
    assert (
        conn.execute("SELECT count(*) FROM synthetic_definitions").fetchone()[0]
        == before
    )


def test_only_snapshot_boards_can_be_curated(conn: sqlite3.Connection) -> None:
    synthetic.define(conn, "Live", '[layout]\ngroup_by = "board"\n')
    with pytest.raises(curation.CurationError, match="only snapshot boards"):
        curation.apply(conn, "Live", "rename", group="x", name="y")
