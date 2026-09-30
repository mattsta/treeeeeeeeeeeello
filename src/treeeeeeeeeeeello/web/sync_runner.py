"""Run workspace syncs in a background thread so the UI can start and watch them."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..client import TrelloClient
from ..config import AppConfig, load_credentials
from ..store import Store, utcnow
from ..sync import WorkspaceSync

log = logging.getLogger("treeeeeeeeeeeello.sync")


@dataclass
class SyncStatus:
    running: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    lines: list[str] = field(default_factory=list)
    run_ids: list[int] = field(default_factory=list)


class SyncRunner:
    """At most one sync at a time; progress lines are kept for the status poll."""

    def __init__(self, config: AppConfig, env_file: Path):
        self.config = config
        self.env_file = env_file
        self.status = SyncStatus()
        self._lock = threading.Lock()
        self.on_finished: Callable[[], None] = lambda: (
            None
        )  # e.g. live pages refetch the new mirror

    def start(self, workspaces: list[str] | None = None, full: bool = False) -> bool:
        with self._lock:
            if self.status.running:
                return False
            self.status = SyncStatus(running=True, started_at=utcnow())
        names = workspaces or sorted(self.config.workspaces)
        threading.Thread(
            target=self._run, args=(names, full), daemon=True, name="trello-sync"
        ).start()
        return True

    def _log(self, line: str) -> None:
        log.info("sync: %s", line.strip())
        self.status.lines.append(line)
        del self.status.lines[:-500]

    def _run(self, names: list[str], full: bool) -> None:
        try:
            with (
                TrelloClient(load_credentials(self.env_file)) as client,
                Store(self.config.db_path) as store,
            ):
                for name in names:
                    ws = self.config.workspace(name)
                    self._log(f"▸ {name} ({ws.organization})")
                    report = WorkspaceSync(
                        client, store, self.config, ws, progress=self._log
                    ).run(full=full)
                    self.status.run_ids.append(report.run_id)
                    self._log(
                        f"  done: {report.boards_fetched} fetched, {len(report.boards_skipped)} unchanged, "
                        f"{report.versions_added} versions, {report.requests} requests"
                    )
        except Exception as exc:  # surfaced in the UI, and in sync_runs for failed runs
            self.status.error = f"{type(exc).__name__}: {exc}"
            log.exception("sync failed")
            self._log(f"✗ {self.status.error}")
        finally:
            self.status.running = False
            self.status.finished_at = utcnow()
            self.on_finished()
