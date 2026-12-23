"""Synthetic and snapshot boards: the same powers in the terminal and on the web."""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import sys
from array import array
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from treeeeeeeeeeeello.cli import app
from treeeeeeeeeeeello.config import load_config
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.plugins import curation, synthetic
from treeeeeeeeeeeello.plugins.base import PluginError
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web import create_app

from .test_report import seed

RULES = (
    '# my rules\n[source]\nboards = ["Alpha", "Beta"]\n[layout]\ngroup_by = "board"\n'
)
SNAPSHOT = """\
[snapshot]
taken_at = "2026-01-01T00:00:00Z"
profile = "tiny"
template = "T0"

[layout]
group_by = "fixed"
order_by = "original"

[[layout.groups]]
name = "garden"
cards = ["c1", "c2"]

[[layout.groups]]
name = "kitchen"
cards = ["c3", "c4", "c7"]
"""
# Two directions: c1, c2, c5 point one way, the others another.
VECTORS = {"c1": (1, 0), "c2": (1, 0.1), "c5": (0.9, 0), "c3": (0, 1), "c4": (0.1, 1)}
CONFIG = """\
[settings]
data_dir = "data"

[embedding]
default = "tiny"

[embedding.profiles.tiny]
gguf = "tiny.gguf"
reference = "example/tiny"
port = 59999
context = 512
"""


class World:
    def __init__(self, tmp_path: Path):
        self.config = tmp_path / "workspaces.config.toml"
        self.config.write_text(CONFIG)
        self.settings = load_config(self.config)
        self.conn: sqlite3.Connection = Store(self.settings.db_path).conn
        LocalLayer(self.conn, actor="test")
        seed(self.conn)
        for card, vector in VECTORS.items():
            self.conn.execute(
                "INSERT INTO embeddings (item_key, card_id, profile, template, purpose, source_hash,"
                " text_hash, prefix, dims, vector, created_at)"
                " VALUES (?, ?, 'tiny', 'T0', 'clustering', 'h', 'h', '', 2, ?, 'now')",
                (card, card, array("f", vector).tobytes()),
            )
        self.conn.commit()
        synthetic.define(self.conn, "Mine", RULES)
        synthetic.build(self.conn, "Mine")
        synthetic.define(self.conn, "Topics", SNAPSHOT)
        synthetic.build(self.conn, "Topics")

    def cli(self, *args: str, ok: bool = True, **kw):
        result = CliRunner().invoke(app, ["--config", str(self.config), *args], **kw)
        assert (result.exit_code == 0) == ok, result.output
        return result

    def json(self, *args: str):
        return json.loads(self.cli(*args, "--json").stdout)

    def web(self, read_only: bool = False) -> TestClient:
        return TestClient(create_app(self.settings, read_only=read_only))

    def topics(self) -> dict[str, list[str]]:
        text = synthetic.latest(self.conn, "Topics")["toml"]
        return {g["name"]: g["cards"] for g in curation.groups_of(text)}


@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()


# --- snapshot boards ------------------------------------------------------------------


def test_curating_from_the_terminal(world: World) -> None:
    first = synthetic.latest(world.conn, "Topics")["id"]
    world.cli("synth", "topic", "rename", "Topics", "garden", "outside")
    world.cli("synth", "topic", "move", "Topics", "C3xx", "outside", "--position", "1")
    world.cli("synth", "topic", "split", "Topics", "herbs", "C2xx")
    assert world.topics() == {
        "outside": ["c3", "c1"],
        "kitchen": ["c4", "c7"],
        "herbs": ["c2"],
    }
    world.cli("synth", "topic", "merge", "Topics", "herbs", "kitchen")
    world.cli("synth", "topic", "move", "Topics", "C1xx")  # out of every topic
    assert world.topics() == {"outside": ["c3"], "kitchen": ["c4", "c7", "c2"]}
    changes = [h["changes"] for h in world.json("synth", "history", "Topics")]
    assert changes[1] == ["merged “herbs” into “kitchen”"]
    assert changes[-1][0].startswith("snapshot taken: 2 topics")
    world.cli("synth", "restore", "Topics", str(first))
    assert world.topics() == {"garden": ["c1", "c2"], "kitchen": ["c3", "c4", "c7"]}
    listed = world.json("synth", "topic", "list", "Topics")
    assert listed[0]["cards"][0] == {"id": "c1", "ref": "C1xx", "name": "card c1"}


def test_moving_to_a_misspelt_topic_makes_no_new_one(world: World) -> None:
    result = world.cli("synth", "topic", "move", "Topics", "C1xx", "kitchn", ok=False)
    assert "no topic 'kitchn'" in result.output
    result = world.cli("synth", "topic", "rename", "Mine", "a", "b", ok=False)
    assert "only snapshot boards" in result.output


def test_compare_suggests_from_stored_vectors_without_a_model(world: World) -> None:
    result = world.json("synth", "compare", "Topics")
    kitchen = next(t for t in result["topics"] if t["name"] == "kitchen")
    assert kitchen["gone"] == ["c7"]  # archived
    new = {n["id"]: n["suggest"] for n in result["new"]}
    assert new["c5"][0]["topic"] == "garden"
    assert "c6" in result["without_vector"] and new["c6"] == []
    assert world.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 0
    assert "no stored vector" in world.cli("synth", "compare", "Topics").output


def test_embedding_for_an_unknown_board_answers_like_compare(world: World) -> None:
    web = world.web()
    for name in ("Nope", "Mine"):  # unknown, and not a snapshot
        read = web.get(f"/s/{name}/compare")
        write = web.post(f"/s/{name}/compare/embed")
        assert (write.status_code, write.json()) == (read.status_code, read.json())
        assert write.status_code == 400


# --- pins -----------------------------------------------------------------------------


def test_pins_the_board_cannot_show_are_listed_and_removed(world: World) -> None:
    world.cli("synth", "pin", "Mine", "C1xx", "Beta")
    world.cli("synth", "pin", "Mine", "C6xx", "Alpha")
    shown = {r["card_id"]: r for r in world.json("synth", "show", "Mine")}
    assert shown["c1"]["pinned_from"] == "Alpha" and shown["c2"]["pinned_from"] is None
    assert "📌" in world.cli("synth", "show", "Mine").stdout
    synthetic.define(
        world.conn, "Mine", RULES.replace('"Alpha", "Beta"', '"Alpha"')
    )  # c6 is no longer selected, and nothing makes a column Beta
    synthetic.build(world.conn, "Mine")
    pins = {p["card_id"]: p for p in world.json("synth", "pins", "Mine")}
    assert not pins["c6"]["shown"] and "no longer select" in pins["c6"]["note"]
    assert pins["c1"]["shown"] and "no longer make this column" in pins["c1"]["note"]
    assert (pins["c1"]["rules_column"], pins["c1"]["actor"]) == ("Alpha", "cli")

    web = world.web()
    assert "/s/Mine/pins" in web.get("/s/Mine").text
    assert "no longer select this card" in web.get("/s/Mine/pins").text
    assert "Unpin" not in world.web(read_only=True).get("/s/Mine/pins").text
    assert web.post("/s/Mine/unpin", data={"card": "c6"}).status_code == 204
    assert web.post("/s/Mine/unpin").status_code == 400  # never "all" by omission
    assert [p["card_id"] for p in world.json("synth", "pins", "Mine")] == ["c1"]
    assert web.post("/s/Mine/unpin", data={"every": "true"}).status_code == 204
    assert world.json("synth", "pins", "Mine") == []
    assert web.get("/s/Nope/pins").status_code == 404


def test_unpin_from_the_terminal(world: World) -> None:
    for card in ("C1xx", "C2xx", "C3xx"):
        world.cli("synth", "pin", "Mine", card, "Beta")
    world.cli("synth", "unpin", "Mine", "C1xx")
    world.cli("synth", "unpin", "Mine", ok=False)
    world.cli("synth", "unpin", "Mine", "--all", input="n\n", ok=False)
    assert len(synthetic.pinned(world.conn, "Mine")) == 2
    world.cli("synth", "unpin", "Mine", "--all", "--yes")
    assert synthetic.pinned(world.conn, "Mine") == []


# --- definitions ----------------------------------------------------------------------


def editor(tmp_path: Path, old: str, new: str) -> dict[str, str]:
    """An $EDITOR that replaces one text in the file it is given."""
    script = tmp_path / "editor.py"
    script.write_text(
        "import pathlib, sys\nf = pathlib.Path(sys.argv[1])\n"
        f"f.write_text(f.read_text().replace({old!r}, {new!r}))\n"
    )
    return {"EDITOR": shlex.join([sys.executable, str(script)]), "VISUAL": ""}


def test_edit_checks_before_saving(world: World, tmp_path: Path) -> None:
    before = synthetic.latest(world.conn, "Mine")
    env = editor(tmp_path, 'group_by = "board"', 'group_by = "nonsense"')
    result = world.cli("synth", "edit", "Mine", env=env, ok=False)
    assert "group_by must be one of" in result.output
    assert synthetic.latest(world.conn, "Mine") == before
    draft = re.search(r"kept in (\S+)", result.output.replace("\n", ""))
    assert draft and "nonsense" in Path(draft[1]).read_text()  # nothing typed is lost

    env = editor(tmp_path, 'group_by = "board"', 'group_by = "list"')
    world.cli("synth", "edit", "Mine", env=env)
    text = world.cli("synth", "toml", "Mine").stdout
    assert text == RULES.replace('group_by = "board"', 'group_by = "list"')
    diff = world.json("synth", "diff", "Mine")["diff"]
    assert '-group_by = "board"' in diff and '+group_by = "list"' in diff
    assert (
        world.cli("synth", "toml", "Mine", "--version", str(before["id"])).stdout
        == RULES
    )
    assert "nothing changed" in world.cli("synth", "edit", "Mine", env=env).output


def test_a_save_over_someone_elses_version_is_pointed_out(world: World) -> None:
    base = synthetic.latest(world.conn, "Mine")["id"]
    synthetic.define(world.conn, "Mine", RULES + "limit = 5\n")
    web = world.web()
    form = {"name": "Mine", "text": RULES + "limit = 9\n", "base": base}
    page = web.post("/synthetic", data=form)
    assert "was saved while you were editing" in page.text and "limit = 9" in page.text
    again = re.search(r'name="base" value="(\d+)"', page.text)
    assert again
    assert web.post("/synthetic", data={**form, "base": again[1]}).status_code == 204
    assert "limit = 9" in synthetic.latest(world.conn, "Mine")["toml"]
    taken = web.post("/synthetic", data={"name": "Mine", "text": RULES})
    assert "already a board" in taken.text


def test_versions_page_shows_words_and_a_diff(world: World) -> None:
    synthetic.define(world.conn, "Mine", RULES + "limit = 5\n")
    ids = [h["id"] for h in curation.history(world.conn, "Mine")]
    web = world.web()
    page = web.get("/s/Mine/versions").text
    assert "rules edited: 1 lines added, 0 removed" in page and "+limit = 5" in page
    assert "Restore" in page
    back = web.get(f"/s/Mine/versions?old={ids[0]}&new={ids[1]}").text
    assert "-limit = 5" in back
    assert web.get("/s/Mine/versions?old=999").status_code == 404
    assert web.get("/s/Nope/versions").status_code == 404
    assert "Restore" not in world.web(read_only=True).get("/s/Mine/versions").text


def test_retiring_hides_a_board_and_keeps_everything(world: World) -> None:
    web = world.web()
    world.cli("synth", "retire", "Mine")
    assert [d["name"] for d in world.json("synth", "list")] == ["Topics"]
    assert [d["name"] for d in world.json("synth", "list", "--retired")] == ["Mine"]
    assert 'href="/s/Mine"' not in web.get("/").text
    assert 'href="/s/Mine"' in web.get("/synthetic").text
    page = web.get("/s/Mine")
    assert "card c1" in page.text and "Bring back" in page.text  # its last build
    assert web.post("/s/Mine/build").status_code == 400
    assert "is retired" in world.cli("synth", "build", "Mine", ok=False).output

    first = curation.history(world.conn, "Mine")[-1]["id"]
    curation.restore(world.conn, "Mine", first)  # old rules don't bring it back
    assert synthetic.is_retired(synthetic.latest(world.conn, "Mine")["toml"])
    assert web.post("/s/Mine/retire", data={"retired": "false"}).status_code == 204
    assert synthetic.latest(world.conn, "Mine")["toml"] == RULES
    words = [h["changes"] for h in curation.history(world.conn, "Mine")]
    assert words == [["brought back"], ["retired"], ["defined"]]


def test_retiring_touches_only_its_own_line() -> None:
    odd = 'description = """\nretired = maybe\n"""\n'
    with pytest.raises(PluginError, match="by hand"):
        synthetic.with_retired(odd, True)
    assert synthetic.with_retired("retired = false\n" + RULES, False) == RULES
