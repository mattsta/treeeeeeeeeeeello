"""Every health check finds what it is for, says how to fix it, and leaks nothing."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from treeeeeeeeeeeello import doctor
from treeeeeeeeeeeello.config import AppConfig, WorkspaceConfig, load_config
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer, cli
from .test_report import seed

ACME = Path(__file__).parent.parent / "docs" / "examples" / "acme.tix.json"


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(
        path=None,
        data_dir=tmp_path / "data",
        workspaces={"one": WorkspaceConfig("one", "org")},
    )
    with Store(cfg.db_path) as store:
        LocalLayer(store.conn)
        seed(store.conn)
        store.conn.commit()
    return cfg


def checks(config: AppConfig, **kw) -> dict[str, doctor.Check]:
    return {c.name: c for c in doctor.run(config, **kw)}


def change(config: AppConfig, sql: str, *params: object) -> None:
    conn = sqlite3.connect(config.db_path)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def test_a_store_that_was_only_imported_is_healthy(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text("")
    done = cli("interchange", "import", str(ACME), config=toml, data_dir=tmp_path / "d")
    assert done.returncode == 0, done.stderr
    result = cli("doctor", config=toml, data_dir=tmp_path / "d")
    assert result.returncode == 0 and "FAIL" not in result.stdout, result.stdout
    assert "none configured ([models])" in " ".join(result.stdout.split())
    as_json = cli("doctor", "--deep", "--json", config=toml, data_dir=tmp_path / "d")
    found = json.loads(as_json.stdout)["checks"]
    groups = [c["group"] for c in found]
    assert groups == sorted(groups, key=list(dict.fromkeys(groups)).index)
    assert not [c for c in found if c["status"] == "fail"]


def test_a_healthy_store_has_no_failures(config: AppConfig) -> None:
    for deep in (False, True):
        found = checks(config, deep=deep)
        assert not [c for c in found.values() if c.status == "fail"]
        assert all(c.group for c in found.values())
        assert all(c.fix for c in found.values() if c.status == "warn")


def test_every_append_only_table_is_watched(config: AppConfig) -> None:
    expected = doctor.expected_triggers()
    assert {"local_ops", "object_versions", "model_calls", "eval_judgments"} <= set(
        expected
    )
    for table, triggers in expected.items():
        for trigger in triggers:
            change(config, f"DROP TRIGGER {trigger}")
            name = "op log" if table == "local_ops" else "history"
            check = checks(config)[f"{name} is append-only"]
            assert check.status == "fail" and trigger in check.detail
            with Store(config.db_path) as store:  # what starting the server does
                LocalLayer(store.conn)
    assert checks(config)["history is append-only"].status == "ok"


def test_credentials_are_never_shown(config: AppConfig, tmp_path: Path, monkeypatch):
    for name in ("API_KEY", "TRELLO_TOKEN", "API_TOKEN", "API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / "env"
    assert checks(config, env_file=env)["Trello credentials"].status == "warn"
    env.write_text("API_KEY=k3yk3yk3y\nTRELLO_TOKEN=t0kent0ken\n")
    found = checks(config, env_file=env)
    assert found["Trello credentials"].status == "ok"
    text = str(list(found.values()))
    assert "k3y" not in text and "t0ken" not in text


def test_broken_references_and_orphans(config: AppConfig) -> None:
    change(config, "INSERT INTO model_call_cards VALUES (77, 'c1')")
    change(config, "DELETE FROM lists WHERE id = 'l1'")
    found = checks(config)
    assert found["references"].status == "fail"
    assert "model_call_cards" in found["references"].detail
    assert found["orphaned rows"].status == "warn"
    assert "cards without their list" in found["orphaned rows"].detail
    assert "rebuild" in found["orphaned rows"].fix


def test_size_compaction_and_vacuum_hints(config: AppConfig, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "COMPACT_HINT_BYTES", 1000)
    monkeypatch.setattr(doctor, "VACUUM_HINT_BYTES", 1000)
    assert not checks(config)["store size"].fix
    change(
        config,
        "INSERT INTO model_calls (at, purpose, method, url, request_headers, request_body)"
        " VALUES ('t', 'p', 'POST', 'u', '{}', ?)",
        "x" * 5000,
    )
    change(config, "CREATE TABLE big AS SELECT zeroblob(2000000) AS b")
    change(config, "DROP TABLE big")
    found = checks(config)
    assert "storage compact" in found["store size"].fix
    assert "storage vacuum" in found["free space in the store"].fix


def test_backup_age(config: AppConfig) -> None:
    assert "backup" in checks(config)["newest backup"].fix
    copy = config.data_dir / "backups" / "2026-01-01T000000Z" / "store.sqlite3"
    copy.parent.mkdir(parents=True)
    copy.touch()
    assert checks(config)["newest backup"].status == "ok"
    old = time.time() - 40 * 86400
    os.utime(copy, (old, old))
    check = checks(config)["newest backup"]
    assert check.status == "warn" and "1mo 10d" in check.detail


def test_attachment_files_on_disk(config: AppConfig) -> None:
    import hashlib

    folder = config.attachments_dir
    folder.mkdir()
    for name, content in (("good", b"1234"), ("short", b"12"), ("swapped", b"4321")):
        (folder / name).write_bytes(content)
    (folder / "unknown.part").write_bytes(b"?")
    for name in ("good", "short", "swapped", "gone"):
        change(
            config,
            "INSERT INTO attachment_files VALUES (?, 'c1', ?, 4, ?, 'now', NULL)",
            name,
            f"attachments/{name}",
            hashlib.sha256(b"1234").hexdigest(),
        )
    found = checks(config)
    contents = found["attachment contents"]
    assert contents.status == "fail" and "backup" in contents.fix
    assert "1 recorded but not on disk: gone" in contents.detail
    assert "1 changed since the download: short" in contents.detail
    assert "unknown.part" in found["unknown attachment files"].detail
    deep = checks(config, deep=True)["attachment contents"].detail
    assert "2 changed since the download: short, swapped" in deep


def test_failed_syncs_per_workspace(config: AppConfig) -> None:
    insert = (
        "INSERT INTO sync_runs (workspace, mode, started_at, finished_at, status, error)"
        " VALUES (?, 'full', ?, ?, ?, ?)"
    )
    for workspace, status, error in (
        ("one", "failed", "HTTP 500"),
        ("one", "ok", None),  # recovered: not reported
        ("two", "ok", None),
        ("two", "failed", "HTTP 401"),
    ):
        at = "2026-01-01T00:00:00Z"
        change(config, insert, workspace, at, at, status, error)
    found = checks(config)
    assert "sync of one" not in found
    assert (
        "HTTP 401" in found["sync of two"].detail and "two" in found["sync of two"].fix
    )


def test_logs_and_interrupted_runs(config: AppConfig, monkeypatch) -> None:
    logs = config.data_dir / "logs"
    logs.mkdir()
    (logs / "embed.log").write_text("x" * 5000)
    assert checks(config)["log files"].status == "ok"
    monkeypatch.setattr(doctor, "LOGS_WARN_BYTES", 1000)
    assert "embed.log" in checks(config)["log files"].detail
    assert checks(config)["log files"].status == "warn"

    run = (
        "INSERT INTO plugin_runs (plugin, version, kind, params, params_hash, scope, started_at, status)"
        " VALUES ('stale', '1', 'selector', '{}', '', '{}', ?, 'running')"
    )
    change(config, run, "2999-01-01T00:00:00Z")  # just started
    assert checks(config)["interrupted runs"].status == "ok"
    change(config, run, "2026-01-01T00:00:00Z")
    change(
        config,
        "INSERT INTO eval_runs (started_at, strategies, depth) VALUES ('2026-01-01T00:00:00Z', '[]', 5)",
    )
    check = checks(config)["interrupted runs"]
    assert "plugin run #2, eval run #1" in check.detail and check.fix


def test_split_model_files_must_be_complete(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        '[embedding.profiles.tiny]\ngguf = "tiny-00001-of-00003.gguf"\n'
        'reference = "example/tiny"\nport = 1\ncontext = 512\n'
    )
    cfg = load_config(toml, tmp_path / "data")
    Store(cfg.db_path).close()
    (tmp_path / "tiny-00001-of-00003.gguf").write_text("GGUF")
    (tmp_path / "tiny-00002-of-00003.gguf").touch()  # a download that never got going
    check = checks(cfg)["model tiny"]
    assert check.status == "warn" and "00001-of" not in check.detail
    assert "00002-of-00003" in check.detail and "00003-of-00003" in check.detail


def test_a_check_that_cannot_run_is_reported(config: AppConfig) -> None:
    change(config, "DROP TABLE attachment_files")
    found = checks(config)
    assert found["attachment files"].status == "fail"
    assert "could not be checked" in found["attachment files"].detail
    assert "memory" in found  # the others still run


def test_the_web_page_groups_the_checks(web_server: WebServer) -> None:
    assert web_server.post("/ops/doctor").status_code == 200
    for _ in range(100):
        text = web_server.get("/ops/doctor").text
        if "Last run" in text:
            break
        time.sleep(0.1)
    for group in ("setup", "store", "sync and files", "machine", "models"):
        assert text.count(f'<th colspan="3">{group}</th>') == 1
