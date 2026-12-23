"""Automatic syncs and backups while the web server runs ([schedule] in the config).

What is due is worked out from what is recorded, never from memory: the last good
row of `sync_runs` for every configured workspace, and the newest backup on disk. So
a restart neither forgets a run nor repeats one, and a sync or backup made by hand
counts too. Failures are kept in `<data dir>/schedule.json`, because some leave no
other trace (missing credentials, a full disk); after one, the next try waits 5
minutes, then 10, 20, and so on.

An attempt is written down as interrupted before it starts, so a server that dies in
the middle also waits before it tries again.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import IO, TYPE_CHECKING, Any

from . import backups
from .config import AppConfig
from .jobs import Job, JobContext, JobQueue
from .store import SyncBusy, connect, utcnow

if TYPE_CHECKING:
    from .web.sync_runner import SyncRunner, SyncStatus

log = logging.getLogger("treeeeeeeeeeeello.schedule")

TICK_S = 30.0
FIRST_RETRY = timedelta(minutes=5)
LONGEST_RETRY = timedelta(hours=6)
STOP_S = 5.0  # how long shutdown waits for a running sync or backup to stop
SYNC, BACKUP = "sync", "backup"

_state_lock = threading.Lock()


@dataclass(frozen=True)
class Plan:
    """When one kind of automatic work last ran, and when it runs next."""

    every_hours: float | None  # None: not automatic
    last: str | None  # last success, however it was started
    next: str | None  # None: never
    due: bool
    failures: int  # failed automatic runs in a row, 0 once one succeeded
    last_failure: dict[str, str] | None  # {"at", "error"}
    note: str | None = None


# --- recorded failures -------------------------------------------------------------------


def _read(config: AppConfig) -> dict[str, dict[str, Any]]:
    try:
        state = json.loads((config.data_dir / "schedule.json").read_text())
    except OSError, ValueError:
        return {}
    if not isinstance(state, dict):
        return {}
    return {
        kind: entry
        for kind, entry in state.items()
        if isinstance(entry, dict)
        and _time(entry.get("at")) is not None
        and isinstance(entry.get("failures"), int)
        and isinstance(entry.get("error"), str)
    }


def _write(config: AppConfig, kind: str, entry: dict[str, Any] | None) -> None:
    with _state_lock:
        state = _read(config)
        state.pop(kind, None)
        if entry is not None:
            state[kind] = entry
        path = config.data_dir / "schedule.json"
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(path)


class Attempt:
    """One automatic run. Made before the work starts; then one of the three ends."""

    def __init__(self, config: AppConfig, kind: str, failures: int):
        self.config, self.kind = config, kind
        self.failures = failures + 1
        self.before = _read(config).get(kind)
        self.failed("interrupted: the server stopped before this run finished")

    def failed(self, error: str) -> None:
        entry = {"at": utcnow(), "error": error, "failures": self.failures}
        _write(self.config, self.kind, entry)

    def succeeded(self) -> None:
        """Keeps the last failure for display, but no longer waits because of it."""
        _write(self.config, self.kind, self.before and {**self.before, "failures": 0})

    def withdrawn(self) -> None:
        """It did not really run (another sync was running, or we are shutting down)."""
        _write(self.config, self.kind, self.before)


# --- what is due -------------------------------------------------------------------------


def _time(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(value)
    except TypeError, ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def retry_after(failures: int) -> timedelta:
    return min(FIRST_RETRY * 2 ** min(failures - 1, 20), LONGEST_RETRY)


def _plan(
    every_hours: float | None,
    last: str | None,
    failure: dict[str, Any] | None,
    now: datetime,
    note: str | None = None,
) -> Plan:
    done = _time(last)
    failures = 0
    if failure and failure["failures"] > 0:
        failed_at = _time(failure["at"])
        if done is None or failed_at > done:  # else it worked since, by hand
            failures = failure["failures"]
    shown = failure and {"at": failure["at"], "error": failure["error"]}
    if every_hours is None or note is not None:
        return Plan(every_hours, last, None, False, failures, shown, note)
    interval = timedelta(hours=every_hours)
    when = done + interval if done else now
    if failures:
        when = max(when, failed_at + min(retry_after(failures), interval))
    return Plan(every_hours, last, _stamp(when), when <= now, failures, shown)


def _recorded_syncs(config: AppConfig) -> tuple[str | None, dict[str, str] | None]:
    """(when every configured workspace had last synced, the last failed run)."""
    names = sorted(config.workspaces)
    if not names or not config.db_path.exists():
        return None, None
    marks = ", ".join("?" for _ in names)
    try:
        with closing(connect(config.db_path, read_only=True)) as conn:
            good = conn.execute(
                "SELECT max(finished_at) FROM sync_runs WHERE status = 'ok'"
                f" AND workspace IN ({marks}) GROUP BY workspace",
                names,
            ).fetchall()
            bad = conn.execute(
                "SELECT workspace, coalesce(finished_at, started_at) AS at, error"
                f" FROM sync_runs WHERE status = 'failed' AND workspace IN ({marks})"
                " ORDER BY id DESC LIMIT 1",
                names,
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None, None
    last = min(r[0] for r in good) if len(good) == len(names) else None
    return last, bad and {
        "at": bad["at"],
        "error": f"{bad['workspace']}: {bad['error']}",
    }


def sync_plan(config: AppConfig, now: datetime | None = None) -> Plan:
    last, recorded = _recorded_syncs(config)
    plan = _plan(
        config.schedule.sync_every_hours,
        last,
        _read(config).get(SYNC),
        now or datetime.now(UTC),
        None if config.workspaces else "no workspaces are configured",
    )
    shown = plan.last_failure
    if recorded and (shown is None or recorded["at"] > shown["at"]):
        shown = recorded
    return Plan(**{**asdict(plan), "last_failure": shown})


def backup_plan(config: AppConfig, now: datetime | None = None) -> Plan:
    """The newest full backup counts, scheduled or manual. A safety backup made by a
    restore does not (it holds what was replaced), nor one without attachments."""
    last = next(
        (
            b.created_at
            for b in backups.list_backups(config)
            if b.kind in (backups.SCHEDULED, backups.MANUAL)
            and b.attachments is not None
        ),
        None,
    )
    return _plan(
        config.schedule.backup_every_hours,
        last,
        _read(config).get(BACKUP),
        now or datetime.now(UTC),
    )


def status(config: AppConfig, now: datetime | None = None) -> dict[str, Any]:
    """Last and next sync and backup and the last failure of each, for people and --json."""
    return {
        SYNC: asdict(sync_plan(config, now)),
        BACKUP: asdict(backup_plan(config, now)),
        "backup_keep": config.schedule.backup_keep,
    }


# --- doing it ----------------------------------------------------------------------------


class Scheduler:
    """A thread in the web server that starts what is due: syncs through the
    SyncRunner, backups as jobs. With several servers on one data dir, one does it."""

    def __init__(
        self,
        config: AppConfig,
        jobs: JobQueue,
        syncer: SyncRunner,
        tick_s: float = TICK_S,
    ):
        self.config, self.jobs, self.syncer, self.tick_s = config, jobs, syncer, tick_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._leading: IO[str] | None = None
        self._backup: Job | None = None
        self._backup_attempt: Attempt | None = None
        self._complaint: str | None = None

    @property
    def wanted(self) -> bool:
        s = self.config.schedule
        return s.sync_every_hours is not None or s.backup_every_hours is not None

    def start(self) -> None:
        if not self.wanted:
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="schedule")
        self._thread.start()
        log.info(
            "schedule on: sync every %s h, back up every %s h",
            self.config.schedule.sync_every_hours or "–",
            self.config.schedule.backup_every_hours or "–",
        )

    def stop(self) -> None:
        """Start nothing more, and give a sync or scheduled backup under way a moment to
        stop at its next step; it is then due again when a server next starts."""
        self._stop.set()
        deadline = time.monotonic() + STOP_S
        if self._thread is not None:
            self._thread.join(STOP_S)
        if (job := self._backup) is not None and not job.finished:
            self.jobs.cancel(job.id, "the server is shutting down")
            if job.started_at is None and self._backup_attempt is not None:
                self._backup_attempt.withdrawn()  # it was still waiting its turn
        self.syncer.stop(max(0.1, deadline - time.monotonic()))
        while job is not None and not job.finished and time.monotonic() < deadline:
            time.sleep(0.05)
        if self._leading is not None:
            self._leading.close()
            self._leading = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
                self._complaint = None
            except Exception as exc:  # noqa: BLE001 — a bad moment must not end the schedule
                if str(exc) != self._complaint:
                    log.exception("the schedule could not be checked; trying again")
                self._complaint = str(exc)
            self._stop.wait(self.tick_s)

    def tick(self) -> None:
        """Start whatever is due now."""
        if not self._lead():
            return
        for part in (self._sync_if_due, self._backup_if_due):
            if not self._stop.is_set():
                part()

    def _lead(self) -> bool:
        if self._leading is None:
            fh = (self.config.data_dir / "schedule.lock").open("w")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                return False
            self._leading = fh
        return True

    def _sync_if_due(self) -> None:
        if self.config.schedule.sync_every_hours is None or self.syncer.status.running:
            return
        if not (plan := sync_plan(self.config)).due:
            return
        try:
            with backups.sync_lock(self.config.data_dir):
                pass
        except SyncBusy:
            return  # from the terminal, say; if it succeeds nothing is due any more
        attempt = Attempt(self.config, SYNC, plan.failures)

        def done(result: SyncStatus) -> None:
            if result.busy or result.stopped:
                attempt.withdrawn()
            elif result.error:
                attempt.failed(result.error)
                self._log_failure(SYNC, attempt, result.error)
            else:
                attempt.succeeded()

        log.info("scheduled sync is due; starting it")
        if not self.syncer.start(done=done):
            attempt.withdrawn()

    def _backup_if_due(self) -> None:
        if self.config.schedule.backup_every_hours is None:
            return
        if self._backup is not None and not self._backup.finished:
            return
        if not (plan := backup_plan(self.config)).due:
            return
        attempt = Attempt(self.config, BACKUP, plan.failures)
        self._backup_attempt = attempt

        def work(jc: JobContext) -> dict[str, Any]:
            return self._run_backup(attempt, jc.progress)

        self._backup = self.jobs.submit(
            "ops", f"scheduled-backup|{time.time()}", "scheduled backup", work
        )

    def _run_backup(self, attempt: Attempt, progress: Callable[..., None]) -> dict:
        try:
            made = backups.create(self.config, backups.SCHEDULED, progress=progress)
        except Exception as exc:
            if self._stop.is_set():
                attempt.withdrawn()
            else:
                attempt.failed(f"{type(exc).__name__}: {exc}")
                self._log_failure(BACKUP, attempt, str(exc))
            raise
        attempt.succeeded()
        removed: list[str] = []
        if (keep := self.config.schedule.backup_keep) is not None:
            # A failure here fails the job, not the schedule: the backup itself is fine.
            removed = backups.prune(self.config, keep, progress=progress)
        return {"backup": made.name, "bytes": made.size, "pruned": removed}

    def _log_failure(self, kind: str, attempt: Attempt, error: str) -> None:
        log.error(
            "scheduled %s failed (%d in a row): %s", kind, attempt.failures, error
        )
