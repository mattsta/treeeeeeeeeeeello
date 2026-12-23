"""Run workspace syncs in a background thread so the UI can start and watch them."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..client import TrelloClient
from ..config import AppConfig, load_credentials
from ..store import Store, SyncBusy, utcnow
from ..sync import WorkspaceSync

log = logging.getLogger("treeeeeeeeeeeello.sync")


class Stopped(Exception):
    """Raised inside a sync, at its next progress line, once stop() was called."""


@dataclass
class SyncStatus:
    running: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    busy: bool = False  # not run: another sync or an import holds the store
    stopped: bool = False  # ended early because the server is shutting down
    lines: list[str] = field(default_factory=list)
    run_ids: list[int] = field(default_factory=list)


class SyncRunner:
    """At most one sync at a time; progress lines are kept for the status poll."""

    def __init__(self, config: AppConfig, env_file: Path):
        self.config = config
        self.env_file = env_file
        self.status = SyncStatus()
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self.on_finished: Callable[[], None] = lambda: (
            None
        )  # e.g. live pages refetch the new mirror

    def start(
        self,
        workspaces: list[str] | None = None,
        full: bool = False,
        done: Callable[[SyncStatus], None] | None = None,
    ) -> bool:
        """False if a sync is already running here. `done` gets the final status."""
        with self._lock:
            if self.status.running or self._stopping.is_set():
                return False
            self.status = SyncStatus(running=True, started_at=utcnow())
            names = workspaces or sorted(self.config.workspaces)
            self._thread = threading.Thread(
                target=self._run,
                args=(names, full, done),
                daemon=True,
                name="trello-sync",
            )
            self._thread.start()
        return True

    def stop(self, timeout_s: float = 5) -> None:
        """Start no more syncs, and let a running one end at its next progress line,
        so its run is recorded as ended. What it already stored is kept."""
        with self._lock:
            self._stopping.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout_s)

    def _log(self, line: str) -> None:
        log.info("sync: %s", line.strip())
        self.status.lines.append(line)
        del self.status.lines[:-500]

    def _progress(self, line: str) -> None:
        self._log(line)
        if self._stopping.is_set():
            raise Stopped("the server is shutting down")

    def _run(
        self,
        names: list[str],
        full: bool,
        done: Callable[[SyncStatus], None] | None,
    ) -> None:
        errors: list[str] = []
        try:
            with (
                TrelloClient(load_credentials(self.env_file)) as client,
                Store(self.config.db_path) as store,
            ):
                for name in names:
                    try:
                        self._sync_one(client, store, name, full)
                    except SyncBusy, Stopped:
                        raise
                    except (
                        Exception
                    ) as exc:  # the other workspaces still get their turn
                        errors.append(f"{name}: {type(exc).__name__}: {exc}")
                        log.exception("sync of %s failed", name)
                        self._log(f"✗ {errors[-1]}")
        except Exception as exc:  # surfaced in the UI, and in sync_runs for failed runs
            self.status.busy = isinstance(exc, SyncBusy)
            self.status.stopped = isinstance(exc, Stopped)
            errors.append(f"{type(exc).__name__}: {exc}")
            if not (self.status.busy or self.status.stopped):
                log.exception("sync failed")
            self._log(f"✗ {errors[-1]}")
        finally:
            self.status.error = "; ".join(errors) or None
            self.status.finished_at = utcnow()
            self.status.running = False
            try:
                if done is not None:
                    done(self.status)
            except Exception:
                log.exception("the outcome of the sync could not be recorded")
            self.on_finished()

    def _sync_one(
        self, client: TrelloClient, store: Store, name: str, full: bool
    ) -> None:
        ws = self.config.workspace(name)
        self._progress(f"▸ {name} ({ws.organization})")
        report = WorkspaceSync(
            client, store, self.config, ws, progress=self._progress
        ).run(full=full)
        self.status.run_ids.append(report.run_id)
        self._log(
            f"  done: {report.boards_fetched} fetched, {len(report.boards_skipped)} unchanged, "
            f"{report.versions_added} versions, {report.requests} requests"
        )
