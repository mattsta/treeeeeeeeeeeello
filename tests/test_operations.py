"""Operator tools: doctor finds problems and says how to fix them; config is validated."""

from __future__ import annotations

from pathlib import Path

import pytest

from treeeeeeeeeeeello import doctor
from treeeeeeeeeeeello.config import ConfigError, load_config
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer
from .test_report import seed


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "workspaces.config.toml"
    path.write_text(
        '[settings]\ndata_dir = "data"\n\n[workspaces.one]\norganization = "org"\n'
    )
    cfg = load_config(path)
    store = Store(cfg.db_path)
    layer = LocalLayer(store.conn, actor="test")
    seed(store.conn)
    layer.update("card", "c1", name="edited")
    store.conn.close()
    return cfg


def by_name(checks: list[doctor.Check]) -> dict[str, doctor.Check]:
    return {c.name: c for c in checks}


def test_a_healthy_store(config) -> None:
    checks = by_name(doctor.run(config))
    assert checks["integrity (quick_check)"].status == "ok"
    assert (
        checks["local edits"].status == "ok"
        and "1 patches match" in checks["local edits"].detail
    )
    assert checks["op log is append-only"].status == "ok"
    assert (
        checks["last sync"].status == "warn"
    )  # never synced: says so, and how to fix it
    assert "fetch-all" in checks["last sync"].fix
    assert doctor.worst(list(checks.values())) == "warn"


def test_patches_that_disagree_with_the_op_log_are_found_and_repaired(config) -> None:
    store = Store(config.db_path)
    store.conn.execute('UPDATE local_patches SET patch = \'{"name": "tampered"}\'')
    store.conn.commit()
    check = by_name(doctor.run(config))["local edits"]
    assert check.status == "fail" and "local repair" in check.fix
    assert LocalLayer(store.conn, actor="test").repair() == 1
    store.conn.close()
    assert by_name(doctor.run(config))["local edits"].status == "ok"


@pytest.mark.parametrize(
    "body, message",
    [
        ("[server]\nthreadz = 4\n", "unknown keys"),
        ("[server]\nthreads = 0\n", "positive number"),
    ],
)
def test_server_settings_are_validated(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "c.toml"
    path.write_text(body)
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_server_settings_default_and_override(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text("[server]\nthreads = 8\n")
    cfg = load_config(path)
    assert (
        cfg.server_setting("threads") == 8 and cfg.server_setting("lease_ttl_s") == 15
    )


def test_ops_actions_run_as_jobs(web_server: WebServer) -> None:
    import time

    for action in ("doctor", "checkpoint", "backup"):
        assert web_server.post(f"/ops/{action}").status_code == 200
    for _ in range(50):  # the three jobs finish in order
        jobs = web_server.get("/ops.json").json()["jobs"]
        if jobs["queued"] == 0 and jobs["running"] == 0:
            break
        time.sleep(0.2)
    assert "integrity" in web_server.get("/ops/doctor").text
    backups = list((web_server.data_dir / "backups").glob("*/*.sqlite3"))
    assert len(backups) == 1
    assert web_server.post("/ops/nope").status_code == 404
