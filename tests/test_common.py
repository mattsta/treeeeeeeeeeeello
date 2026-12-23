"""What every command shares: plain output, a readable store, credentials, repair."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from treeeeeeeeeeeello import markdown
from treeeeeeeeeeeello.config import load_env
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store, connect

from .conftest import cli
from .test_report import seed

EXAMPLE = Path(__file__).parent.parent / "docs/examples/acme.tix.json"


@pytest.fixture
def options(tmp_path: Path) -> dict[str, Path]:
    config = tmp_path / "c.toml"
    config.write_text('[settings]\ndata_dir = "data"\n')
    return {"config": config, "data_dir": tmp_path / "data"}


def test_reading_works_right_after_an_import(options) -> None:
    done = cli("interchange", "import", str(EXAMPLE), **options)
    assert done.returncode == 0, done.stderr
    for command in (["search", "login"], ["cards"], ["report"]):
        result = cli(*command, **options)
        assert result.returncode == 0, result.stdout + result.stderr


def test_bracketed_text_is_printed_as_it_is(options) -> None:
    conn = Store(options["data_dir"] / "treeeeeeeeeeeello.sqlite3").conn
    seed(conn)
    conn.execute("UPDATE boards SET name = '[red] Alpha' WHERE id = 'b1'")
    conn.commit()
    conn.close()
    assert "[red] Alpha" in cli("boards", **options).stdout
    refused = cli("synth", "define", "a/b", "-f", str(EXAMPLE), **options)
    assert refused.returncode == 1 and "Traceback" not in refused.stderr
    assert "[embedding" in cli("embed", "serve", **options).stderr


def test_named_variables_come_from_the_environment(tmp_path, monkeypatch) -> None:
    env = tmp_path / ".env"
    env.write_text("MY_KEY=file\n")
    monkeypatch.setenv("MY_KEY", "environment")
    assert load_env(env)["MY_KEY"] == "file"
    assert load_env(env, "MY_KEY")["MY_KEY"] == "environment"


def test_repair_waits_for_an_edit_in_progress(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    conn = Store(path).conn
    LocalLayer(conn)
    seed(conn)
    conn.commit()
    LocalLayer(conn).update("card", "c1", name="first")
    conn.execute("DELETE FROM local_patches")
    conn.commit()
    writer = connect(path, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    repaired: list[int] = []

    def repair() -> None:
        own = connect(path)
        repaired.append(LocalLayer(own, init_schema=False).repair())
        own.close()

    thread = threading.Thread(target=repair)
    thread.start()
    time.sleep(0.3)
    assert not repaired  # it waits for the writer
    LocalLayer(writer, init_schema=False).update("card", "c2", name="second")
    thread.join(10)
    names = {
        r[0] for r in sqlite3.connect(path).execute("SELECT id FROM local_patches")
    }
    assert names == {"c1", "c2"}


def test_previews_read_like_text() -> None:
    text = "# Plan\n- see [the cat](/r/TC-1) and **do** `it`\n> quote\n![x](a.png)"
    assert markdown.plain(text) == "Plan\nsee the cat and do it\nquote\nx"
