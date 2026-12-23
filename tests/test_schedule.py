"""The schedule: due from what is recorded, backed off after failures, stopped cleanly."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import httpx
import pytest

from treeeeeeeeeeeello import backups, procs, schedule
from treeeeeeeeeeeello.config import ConfigError, ScheduleConfig, load_config
from treeeeeeeeeeeello.jobs import JobQueue
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web import sync_runner
from treeeeeeeeeeeello.web.sync_runner import SyncRunner

from .conftest import cli, free_port

NOW = datetime(2026, 5, 1, 12, tzinfo=UTC)


def stamp(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "c.toml"
    path.write_text(
        '[settings]\ndata_dir = "data"\nother_boards = false\n'
        "[schedule]\nsync_every_hours = 6\nbackup_every_hours = 24\nbackup_keep = 2\n"
        '[workspaces.one]\norganization = "o1"\n[workspaces.two]\norganization = "o2"\n'
    )
    cfg = load_config(path)
    Store(cfg.db_path).close()
    return cfg


def ran(config, workspace: str, hours_ago: float, status: str = "ok", error=None):
    with Store(config.db_path) as store:
        store.conn.execute(
            "INSERT INTO sync_runs (workspace, mode, started_at, finished_at, status, error)"
            " VALUES (?, 'incremental', ?, ?, ?, ?)",
            (workspace, stamp(hours_ago), stamp(hours_ago), status, error),
        )
        store.conn.commit()


def only(config, **settings):
    return replace(config, schedule=ScheduleConfig(**settings))


# --- configuration -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "body, message",
    [
        ("sync_every_hour = 4", "unknown keys"),
        ("sync_every_hours = 0", "positive number"),
        ("sync_every_hours = true", "positive number"),
        ("backup_every_hours = inf", "positive number"),
        ('backup_every_hours = "6"', "positive number"),
        ("backup_keep = 0", "at least 1"),
        ("backup_keep = 1.5", "at least 1"),
    ],
)
def test_the_section_is_validated(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "c.toml"
    path.write_text(f"[schedule]\n{body}\n")
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_nothing_is_automatic_by_default(config) -> None:
    off = only(config)
    assert not schedule.sync_plan(off).due and not schedule.backup_plan(off).due
    scheduler = schedule.Scheduler(off, None, None)
    scheduler.start()
    assert scheduler._thread is None


# --- what is due -------------------------------------------------------------------------


def test_sync_is_due_from_the_last_good_run_of_every_workspace(config) -> None:
    ran(config, "one", 1)
    ran(config, "import:sheet", 1)
    assert schedule.sync_plan(config, NOW).due  # "two" never synced
    ran(config, "two", 5)
    plan = schedule.sync_plan(config, NOW)
    assert (plan.last, plan.next, plan.due) == (stamp(5), stamp(-1), False)
    ran(config, "two", 0.5, "failed", "boom")
    plan = schedule.sync_plan(config, NOW)
    assert plan.last == stamp(5) and "two: boom" in plan.last_failure["error"]
    assert schedule.sync_plan(config, NOW + timedelta(hours=1)).due


def test_sync_without_workspaces_says_so(config) -> None:
    plan = schedule.sync_plan(replace(config, workspaces={}), NOW)
    assert not plan.due and plan.next is None and "no workspaces" in plan.note


def test_backup_is_due_from_the_newest_full_backup_on_disk(config) -> None:
    now = datetime.now(UTC)
    assert schedule.backup_plan(config, now).due
    backups.create(config, attachments=False)
    backups.create(config, backups.SAFETY)
    assert schedule.backup_plan(config, now).due
    backups.create(config)
    assert not schedule.backup_plan(config, now).due
    assert schedule.backup_plan(config, now + timedelta(hours=25)).due


def test_failures_back_off_and_survive_a_restart(config) -> None:
    waits = [schedule.retry_after(n).total_seconds() / 60 for n in (1, 2, 3, 50)]
    assert waits == [5, 10, 20, 360]
    schedule.Attempt(config, schedule.BACKUP, 0)  # and then the server died
    plan = schedule.backup_plan(config)
    assert not plan.due and plan.failures == 1
    assert "interrupted" in plan.last_failure["error"]
    again = schedule.Attempt(config, schedule.BACKUP, plan.failures)
    again.failed("disk full")
    soon = datetime.now(UTC)
    assert schedule.backup_plan(config, soon).failures == 2
    assert not schedule.backup_plan(config, soon + timedelta(minutes=9)).due
    assert schedule.backup_plan(config, soon + timedelta(minutes=11)).due


def test_success_by_hand_ends_the_backoff(config) -> None:
    schedule.Attempt(config, schedule.SYNC, 0).failed("no network")
    for name in ("one", "two"):
        with Store(config.db_path) as store:
            store.conn.execute(
                "INSERT INTO sync_runs (workspace, mode, started_at, finished_at, status)"
                " VALUES (?, 'full', '2099-01-01T00:00:00Z', '2099-01-01T00:00:00Z', 'ok')",
                (name,),
            )
            store.conn.commit()
    plan = schedule.sync_plan(config)
    assert plan.failures == 0 and plan.last_failure["error"] == "no network"


def test_a_broken_state_file_is_ignored(config) -> None:
    for text in ("{", "[]", '{"backup": {"at": "x"}}'):
        (config.data_dir / "schedule.json").write_text(text)
        assert schedule.backup_plan(config).due


# --- running it --------------------------------------------------------------------------


class FakeSync:
    """Stands in for WorkspaceSync: records a run, like the real one, without Trello."""

    fail: ClassVar[set[str]] = set()
    hold: threading.Event | None = None
    runs: ClassVar[list[str]] = []

    def __init__(self, _client, store, _config, workspace, progress):
        self.store, self.name, self.progress = store, workspace.name, progress

    def run(self, full: bool = False):
        with self.store.sync_lock():
            FakeSync.runs.append(self.name)
            run_id = self.store.start_run(self.name, "incremental")
            try:
                while self.hold is not None and not self.hold.is_set():
                    self.progress("working")
                    time.sleep(0.01)
                if self.name in self.fail:
                    raise RuntimeError("Trello said no")
            except BaseException as exc:
                self.store.finish_run(run_id, "failed", repr(exc))
                raise
            self.store.finish_run(run_id, "ok")
        return sync_runner_report(run_id)


def sync_runner_report(run_id: int):
    from treeeeeeeeeeeello.sync import SyncReport

    return SyncReport(run_id=run_id, mode="incremental")


@pytest.fixture
def fake(monkeypatch, tmp_path: Path):
    FakeSync.fail, FakeSync.hold, FakeSync.runs = set(), None, []
    monkeypatch.setattr(sync_runner, "WorkspaceSync", FakeSync)
    monkeypatch.setenv("API_KEY", "k" * 32)
    monkeypatch.setenv("TRELLO_TOKEN", "invented")
    return FakeSync


def make(config, tmp_path: Path) -> schedule.Scheduler:
    return schedule.Scheduler(
        config,
        JobQueue(config.db_path),
        SyncRunner(config, tmp_path / "no.env"),
        tick_s=0.05,
    )


def wait(condition, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def finish(scheduler: schedule.Scheduler) -> None:
    """Until what was started has ended and its outcome is recorded."""
    if scheduler.syncer._thread is not None:
        scheduler.syncer._thread.join(20)
    wait(lambda: scheduler._backup is None or scheduler._backup.finished)


def test_due_work_runs_once(config, fake, tmp_path: Path) -> None:
    scheduler = make(config, tmp_path)
    scheduler.start()
    wait(lambda: schedule.sync_plan(config).last and backups.list_backups(config))
    time.sleep(0.3)  # several more ticks
    scheduler.stop()
    assert fake.runs == ["one", "two"]
    (made,) = backups.list_backups(config)
    assert made.kind == "scheduled"
    assert [j.title for j in scheduler.jobs.recent()] == ["scheduled backup"]
    again = make(config, tmp_path)  # a restart repeats nothing
    again.tick()
    finish(again)
    again.stop()
    assert len(fake.runs) == 2 and len(backups.list_backups(config)) == 1


def test_a_failed_sync_is_kept_and_not_retried_at_once(
    config, fake, tmp_path: Path
) -> None:
    fake.fail = {"one"}
    scheduler = make(only(config, sync_every_hours=6), tmp_path)
    for _ in range(3):
        scheduler.tick()
        finish(scheduler)
    scheduler.stop()
    assert fake.runs == ["one", "two"]  # the second still got its turn
    plan = schedule.sync_plan(config)
    assert plan.failures == 1 and not plan.due
    assert "Trello said no" in plan.last_failure["error"]


def test_missing_credentials_are_a_recorded_failure(
    config, fake, tmp_path: Path, monkeypatch
) -> None:
    for name in ("API_KEY", "TRELLO_TOKEN"):
        monkeypatch.delenv(name)
    scheduler = make(only(config, sync_every_hours=6), tmp_path)
    scheduler.tick()
    finish(scheduler)
    scheduler.stop()
    assert "API_KEY is not set" in schedule.sync_plan(config).last_failure["error"]


def test_no_sync_while_another_program_syncs(config, fake, tmp_path: Path) -> None:
    scheduler = make(only(config, sync_every_hours=6), tmp_path)
    with backups.sync_lock(config.data_dir):
        scheduler.tick()
        assert not scheduler.syncer.status.running and fake.runs == []
        # Even if it takes the lock in the moment between looking and starting:
        attempt = schedule.Attempt(config, schedule.SYNC, 0)
        results = []
        scheduler.syncer.start(done=results.append)
        finish(scheduler)
        assert results[0].busy
        attempt.withdrawn()
    assert schedule.sync_plan(config).failures == 0
    scheduler.tick()
    finish(scheduler)
    scheduler.stop()
    assert fake.runs == ["one", "two"]


def test_only_one_server_does_it(config, fake, tmp_path: Path) -> None:
    first, second = make(config, tmp_path), make(config, tmp_path)
    assert first._lead() and not second._lead()
    first.stop()
    assert second._lead()
    second.stop()


def test_stopping_ends_a_running_sync_and_does_not_count_as_failure(
    config, fake, tmp_path: Path
) -> None:
    fake.hold = threading.Event()  # never set: runs until stopped
    scheduler = make(only(config, sync_every_hours=6), tmp_path)
    scheduler.start()
    wait(lambda: fake.runs)
    scheduler.stop()
    assert not scheduler._thread.is_alive() and not scheduler.syncer._thread.is_alive()
    assert not scheduler.syncer.start()
    plan = schedule.sync_plan(config)
    assert plan.failures == 0 and plan.due  # the next server picks it up
    with Store(config.db_path) as store:
        rows = store.conn.execute("SELECT status FROM sync_runs").fetchall()
    assert [r[0] for r in rows] == ["failed"]  # closed, not left running


def test_failed_and_pruned_backups(config, fake, tmp_path: Path, monkeypatch) -> None:
    cfg = only(config, backup_every_hours=0.0001, backup_keep=2)
    scheduler = make(cfg, tmp_path)
    for _ in range(4):
        time.sleep(1.1)  # manifests have whole seconds
        scheduler.tick()
        finish(scheduler)
        assert scheduler._backup.status == "done", scheduler._backup.error
    assert len(backups.list_backups(cfg)) == 2

    def full(*_args, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backups, "create", full)
    time.sleep(1.1)
    scheduler.tick()
    finish(scheduler)
    scheduler.stop()
    assert scheduler._backup.status == "failed"
    plan = schedule.backup_plan(cfg)
    assert plan.failures == 1 and "No space left" in plan.last_failure["error"]


# --- the real server ---------------------------------------------------------------------


@pytest.mark.parametrize("read_only", [False, True])
def test_web_pages_and_command_line(tmp_path: Path, read_only: bool) -> None:
    config = tmp_path / "c.toml"
    config.write_text(
        '[settings]\ndata_dir = "data"\n[schedule]\nbackup_every_hours = 24\n'
    )
    cfg = load_config(config)
    with Store(cfg.db_path) as store:
        from treeeeeeeeeeeello.local import LocalLayer

        LocalLayer(store.conn, actor="test")
    old = backups.create(cfg, attachments=False, name="earlier")
    port = free_port()
    extra = ["--read-only"] if read_only else []
    started = cli(
        *("serve", "--background", "--port", str(port), *extra),
        config=config,
        data_dir=cfg.data_dir,
    )
    assert started.returncode == 0, started.stderr
    url = f"http://127.0.0.1:{port}"
    try:

        def get(path: str) -> str:
            response = httpx.get(url + path, timeout=30)
            assert response.status_code == 200, response.text
            return response.text

        restore = get(f"/backups/{old.name}/restore")
        assert (
            "backups restore earlier" in restore and f"procs stop web:{port}" in restore
        )
        assert httpx.get(f"{url}/backups/nope/restore").status_code == 404
        refused = cli(
            *("backups", "restore", old.name, "--yes"),
            config=config,
            data_dir=cfg.data_dir,
        )
        assert refused.returncode == 1 and "procs stop" in refused.stderr
        shown = cli(
            "backups", "schedule", "--json", config=config, data_dir=cfg.data_dir
        )
        if read_only:
            time.sleep(1)
            assert len(backups.list_backups(cfg)) == 1  # it runs nothing
            page = get("/backups")
            assert "runs nothing by itself" in page and "Back up now" not in page
            assert httpx.post(f"{url}/backups").status_code == 403
            assert json.loads(shown.stdout)["servers"] == []
            return
        assert json.loads(shown.stdout)["servers"] == [f"web:{port}"]
        wait(lambda: len(backups.list_backups(cfg)) == 2)
        assert json.loads(get("/schedule.json"))["backup"]["due"] is False
        page = get("/backups")
        assert "Back up now" in page and ">scheduled<" in page and "earlier" in page
        assert "scheduled backup" in get("/jobs")
        # Without its own target it would inherit the form's and replace "Sync now".
        assert re.search(r'hx-get="/schedule/badge"[^>]*hx-target="this"', get("/"))
        assert "failed" not in get("/schedule/badge")

        def job(path: str) -> dict:
            started = httpx.post(url + path, timeout=30)
            assert started.status_code == 200, started.text
            number = re.search(r"/jobs/(\d+)", started.text).group(1)
            wait(lambda: json.loads(get(f"/jobs/{number}.json"))["finished_at"])
            return json.loads(get(f"/jobs/{number}.json"))

        assert job("/backups/earlier/verify")["status"] == "done"
        (old.path / backups.DB_FILENAME).write_bytes(b"broken" * 500)
        bad = job("/backups/earlier/verify")
        assert bad["status"] == "failed" and "cannot be read" in bad["error"]
        assert job("/backups")["status"] == "done"
        assert len(backups.list_backups(cfg)) == 3
    finally:
        procs.stop(f"web:{port}")
