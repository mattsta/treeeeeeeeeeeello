"""Stores that reports and the load test used to trip over: no activity dates,
never opened for editing, no open cards; and the live store is never load-tested
with writes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from treeeeeeeeeeeello import loadtest, procs, report
from treeeeeeeeeeeello.cli import app
from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer, cli
from .test_report import seed

EXAMPLE = Path(__file__).parent.parent / "docs" / "examples" / "acme.tix.json"


def undated(data_dir: Path) -> Store:
    store = Store(AppConfig(path=None, data_dir=data_dir).db_path)
    LocalLayer(store.conn)
    seed(store.conn)
    store.conn.execute("UPDATE cards SET date_last_activity = NULL, created_at = NULL")
    store.conn.commit()
    return store


def test_boards_without_dates_count_zero(tmp_path: Path) -> None:
    conn = undated(tmp_path).conn
    data = report.build(conn, report.scope(conn))
    assert {b["name"]: b["open"] for b in data["boards"]} == {"Alpha": 5, "Beta": 1}
    for board in data["boards"]:
        assert (board["stale"], board["active_30d"], board["created_30d"]) == (0, 0, 0)


def test_the_report_page_renders_without_dates(web_server: WebServer) -> None:
    undated(web_server.data_dir).close()
    for path in ("/report", "/report?grain=year", "/report?board=AAAA"):
        assert web_server.get(path).status_code == 200, path


def test_report_on_a_store_that_was_only_imported(tmp_path: Path) -> None:
    base = ["--data-dir", str(tmp_path)]
    imported = CliRunner().invoke(app, [*base, "interchange", "import", str(EXAMPLE)])
    assert imported.exit_code == 0, imported.output
    result = CliRunner().invoke(app, [*base, "report", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["totals"]["open"] == 3


def test_the_scaffolded_adapter_passes_with_pages(tmp_path: Path) -> None:
    adapters = tmp_path / "adapters"
    config = tmp_path / "workspaces.config.toml"
    config.write_text('[interchange]\nadapters = ["adapters"]\n')
    options = {"config": config, "data_dir": tmp_path / "data"}
    made = cli("interchange", "new-adapter", "demo", "--dir", str(adapters), **options)
    assert made.returncode == 0, made.stderr
    sample = str(adapters / "demo.sample.json")
    checked = cli("interchange", "check", "demo", sample, "--json", **options)
    steps = {s["name"]: s["ok"] for s in json.loads(checked.stdout)["steps"]}
    assert checked.returncode == 0 and steps["pages"], checked.stdout


def test_loadtest_target_without_open_cards(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.sqlite3")
    LocalLayer(store.conn)
    with pytest.raises(LookupError, match="no boards"):
        loadtest.target(store.conn)
    seed(store.conn)
    assert loadtest.target(store.conn)[0] == "b1"
    store.conn.execute("UPDATE cards SET closed = 1")
    board, cards, lists = loadtest.target(store.conn, ["b2"])
    assert (board, cards, lists) == ("b2", [], ["l3"])
    assert loadtest.target(store.conn)[1] == []


def test_loadtest_runs_without_open_cards(web_server: WebServer) -> None:
    store = undated(web_server.data_dir)
    store.conn.execute("UPDATE cards SET closed = 1")
    store.conn.commit()
    result = cli(
        *("loadtest", "--url", web_server.url, "--users", "2", "--seconds", "1"),
        "--json",
        config=web_server.config,
        data_dir=web_server.data_dir,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not json.loads(result.stdout)["errors"]


def test_loadtest_never_writes_to_the_configured_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, copy = tmp_path / "live", tmp_path / "copy"
    undated(live).close()
    undated(copy).close()
    config = tmp_path / "c.toml"
    config.write_text('[settings]\ndata_dir = "live"\n')
    (tmp_path / "link").symlink_to(live)
    for args in ([], ["--data-dir", str(live)], ["--data-dir", str(tmp_path / "link")]):
        result = CliRunner().invoke(
            app, ["--config", str(config), *args, "loadtest", "--write-every", "1"]
        )
        assert result.exit_code == 1 and "your config names" in result.output

    here, there = AppConfig(None, live), AppConfig(None, copy)
    assert not loadtest.writes_live_store(there, here, None)
    server = procs.Proc("web:9999", "web", 1, [], "", port=9999, data_dir=str(live))
    monkeypatch.setattr(procs, "all_procs", lambda **_: [server])
    assert loadtest.writes_live_store(there, here, "http://127.0.0.1:9999")
    server.data_dir = str(copy)
    assert not loadtest.writes_live_store(here, here, "http://127.0.0.1:9999")
