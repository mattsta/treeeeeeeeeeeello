"""Background jobs: heavy work runs here, in lanes, visibly.

Anything that can take more than a moment (embedding cards, chunking, UMAP +
HDBSCAN, sweeps, topic-board builds) is submitted as a job instead of running
inside a web request. Jobs run in lanes, each lane one worker thread in
submission order, so model work (embedding, search, similar cards, eval)
never waits behind a long clustering run, and neither waits behind operator
actions:

- within a lane there is one writer at a time; across lanes, writes are short
  transactions with a busy timeout (no "database is locked");
- numba (UMAP) is never entered from two threads: topics._NUMBA serialises it
  whichever lane runs it (numba aborts the process otherwise);
- identical requests share one job (same key → same job);
- every job reports what it is doing: a current step, done/total and percent,
  a timestamped step log, its duration, and its result or error with the full
  traceback. The same lines go to the server log.

Jobs live in memory (the most recent MAX_KEPT). Their durable effects
(embeddings, model calls, sweeps, builds) are recorded in the store as usual.
"""

from __future__ import annotations

import itertools
import logging
import queue
import sqlite3
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .store import connect, utcnow

log = logging.getLogger("treeeeeeeeeeeello.jobs")


class Cancelled(Exception):
    """Raised inside a job (at a progress step) once it has been cancelled."""


MAX_KEPT = 200  # jobs remembered (metadata, steps, errors)
MAX_RESULTS = 24  # of those, how many keep their result in memory
MAX_STEPS = 400  # step lines kept per job
LOG_EVERY_S = 2.0  # at most one progress line per job per interval in the server log

# Which lane a job kind runs in (anything else: "compute").
LANES = ("model", "compute", "ops")
LANE_OF = {
    "similar": "model",
    "search": "model",
    "eval": "model",
    "embed": "model",
    "categorize": "model",
    "ops": "ops",
}


def lane_of(kind: str) -> str:
    return LANE_OF.get(kind, "compute")


@dataclass
class Job:
    id: int
    kind: str
    key: str
    title: str
    params: dict[str, Any]
    status: str = "queued"  # queued | running | done | failed | cancelled
    created_at: str = field(default_factory=utcnow)
    started_at: str | None = None
    finished_at: str | None = None
    seconds: float | None = None
    message: str = "waiting for earlier jobs"
    done: int | None = None
    total: int | None = None
    steps: list[tuple[str, str]] = field(default_factory=list)
    result: Any = None
    error: str | None = None
    cancel_requested: str | None = None
    traceback: str | None = None
    _started: float = 0.0
    _logged: float = 0.0

    @property
    def lane(self) -> str:
        return lane_of(self.kind)

    @property
    def percent(self) -> float | None:
        if self.done is None or not self.total:
            return None
        return round(100.0 * self.done / self.total, 1)

    @property
    def finished(self) -> bool:
        return self.status in ("done", "failed", "cancelled")

    def view(self, steps: bool = False) -> dict[str, Any]:
        """JSON-safe summary (never the result)."""
        out = {
            k: getattr(self, k)
            for k in (
                "id",
                "kind",
                "lane",
                "key",
                "title",
                "params",
                "status",
                "created_at",
                "started_at",
                "finished_at",
                "seconds",
                "message",
                "done",
                "total",
                "error",
            )
        }
        out["percent"] = self.percent
        out["elapsed"] = (
            round(time.monotonic() - self._started, 1)
            if self.status == "running"
            else self.seconds
        )
        if steps:
            out["steps"] = self.steps
            out["traceback"] = self.traceback
        return out


@dataclass
class JobContext:
    """What a job function gets: its own connection and a progress reporter."""

    conn: sqlite3.Connection
    job: Job
    progress: Callable[..., None]


class JobQueue:
    def __init__(self, db_path: Path, read_only: bool = False):
        self.db_path, self.read_only = db_path, read_only
        self._jobs: OrderedDict[int, Job] = OrderedDict()
        self._fns: dict[int, Callable[[JobContext], Any]] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._queues: dict[str, queue.Queue[int]] = {
            lane: queue.Queue() for lane in LANES
        }
        for lane in LANES:
            threading.Thread(
                target=self._work, args=(lane,), daemon=True, name=f"jobs-{lane}"
            ).start()

    # ------------------------------------------------------------------ submit
    def submit(
        self,
        kind: str,
        key: str,
        title: str,
        fn: Callable[[JobContext], Any],
        params: dict[str, Any] | None = None,
    ) -> Job:
        """Queue `fn` unless a job with this key is queued, running, or done with
        its result still in memory (then that job is returned). Failed and cancelled jobs are retried."""
        with self._lock:
            for job in reversed(self._jobs.values()):
                if (
                    job.key == key
                    and job.status in ("queued", "running", "done")
                    and not job.cancel_requested
                    and (job.status != "done" or job.result is not None)
                ):
                    return job
            job = Job(next(self._ids), kind, key, title, params or {})
            self._jobs[job.id] = job
            self._fns[job.id] = fn
            self._trim()
        position = self.ahead_of(job)
        log.info(
            "job #%d queued in %s lane: %s%s",
            job.id,
            job.lane,
            title,
            f" (behind {position})" if position else "",
        )
        job.steps.append(
            (
                utcnow(),
                f"queued in the {job.lane} lane{f' behind {position} job(s)' if position else ''}",
            )
        )
        self._queues[job.lane].put(job.id)
        return job

    def _trim(self) -> None:
        while len(self._jobs) > MAX_KEPT:
            oldest = next(iter(self._jobs))
            if not self._jobs[oldest].finished:
                break
            self._jobs.pop(oldest)
        kept = [j for j in reversed(self._jobs.values()) if j.result is not None]
        for job in kept[MAX_RESULTS:]:
            job.result = None

    # ------------------------------------------------------------------- query
    def get(self, job_id: int) -> Job | None:
        return self._jobs.get(job_id)

    def find(self, key: str) -> Job | None:
        for job in reversed(self._jobs.values()):
            if job.key == key:
                return job
        return None

    def recent(self, limit: int = 100) -> list[Job]:
        return list(reversed(self._jobs.values()))[:limit]

    def active(self) -> list[Job]:
        return [j for j in self._jobs.values() if not j.finished]

    def ahead_of(self, job: Job) -> int:
        """Unfinished jobs submitted earlier in the same lane (only those delay it)."""
        return sum(
            1
            for j in list(self._jobs.values())
            if not j.finished and j.id < job.id and j.lane == job.lane
        )

    def lanes(self) -> dict[str, dict[str, Any]]:
        """Per lane: queued, running (title), for /ops."""
        out: dict[str, dict[str, Any]] = {
            lane: {"queued": 0, "running": None} for lane in LANES
        }
        for j in list(self._jobs.values()):
            if j.status == "queued":
                out[j.lane]["queued"] += 1
            elif j.status == "running":
                out[j.lane]["running"] = j.title
        return out

    # ------------------------------------------------------------------ worker
    def cancel(self, job_id: int, why: str = "cancelled") -> Job | None:
        """A queued job is dropped; a running one stops at its next progress step
        (work already committed, such as embedded batches, is kept)."""
        job = self._jobs.get(job_id)
        if job is None or job.finished:
            return job
        job.cancel_requested = why
        if job.status == "queued":
            self._finish_cancelled(job, why)
        else:
            job.steps.append((utcnow(), f"cancel requested: {why}"))
            log.info("job #%d: cancel requested (%s)", job.id, why)
        return job

    def _finish_cancelled(self, job: Job, why: str) -> None:
        job.status, job.finished_at = "cancelled", utcnow()
        job.seconds = round(time.monotonic() - job._started, 1) if job._started else 0.0
        job.message = f"cancelled: {why}"
        job.steps.append((job.finished_at, job.message))
        log.info("job #%d cancelled (%s): %s", job.id, why, job.title)

    def _work(self, lane: str) -> None:
        while True:
            job_id = self._queues[lane].get()
            job, fn = self._jobs.get(job_id), self._fns.pop(job_id, None)
            if job is None or fn is None or job.finished:
                continue
            self._run(job, fn)

    def _run(self, job: Job, fn: Callable[[JobContext], Any]) -> None:
        job.status, job.started_at, job._started = "running", utcnow(), time.monotonic()
        job.message = "started"
        job.steps.append((job.started_at, "started"))
        log.info("job #%d started: %s", job.id, job.title)
        conn = connect(self.db_path, check_same_thread=False, read_only=self.read_only)
        try:
            job.result = fn(
                JobContext(
                    conn,
                    job,
                    lambda message, done=None, total=None: self._progress(
                        job, message, done, total
                    ),
                )
            )
            job.status = "done"
        except Cancelled:
            conn.close()
            self._finish_cancelled(job, job.cancel_requested or "cancelled")
            return
        except Exception as exc:  # noqa: BLE001 — every failure is recorded and shown
            job.status, job.error, job.traceback = (
                "failed",
                f"{type(exc).__name__}: {exc}",
                traceback.format_exc(),
            )
            log.error("job #%d failed: %s\n%s", job.id, job.error, job.traceback)
        conn.close()
        job.finished_at, job.seconds = (
            utcnow(),
            round(time.monotonic() - job._started, 1),
        )
        job.message = (
            f"finished in {job.seconds}s"
            if job.status == "done"
            else f"failed: {job.error}"
        )
        job.steps.append((job.finished_at, job.message))
        if job.status == "done":
            log.info("job #%d done in %ss: %s", job.id, job.seconds, job.title)

    def _progress(
        self, job: Job, message: str, done: int | None = None, total: int | None = None
    ) -> None:
        if job.cancel_requested:
            raise Cancelled(job.cancel_requested)
        job.message, job.done, job.total = message, done, total
        if len(job.steps) < MAX_STEPS:
            job.steps.append(
                (utcnow(), message if done is None else f"{message} ({job.percent}%)")
            )
        now = time.monotonic()
        if now - job._logged >= LOG_EVERY_S or (done is not None and done == total):
            job._logged = now
            log.info(
                "job #%d: %s%s",
                job.id,
                message,
                "" if job.percent is None else f" ({job.percent}%)",
            )


def setup_logging(log_file: Path | None = None) -> None:
    """Timestamped app logging to stderr and (optionally) a file, next to uvicorn's own lines."""
    root = logging.getLogger("treeeeeeeeeeeello")
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        from logging.handlers import RotatingFileHandler

        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3)
        )
    for handler in handlers:
        handler.setFormatter(fmt)
        root.addHandler(handler)
    root.propagate = False


def nested(
    progress: Callable[..., None], index: int, count: int, label: str
) -> Callable[..., None]:
    """Progress for step `index` of `count` (e.g. one model of three): prefixes its
    messages and folds its own done/total into the overall percentage."""

    def report(message: str, done: int | None = None, total: int | None = None) -> None:
        within = done / total if done is not None and total else 0.0
        progress(
            f"{label} ({index + 1}/{count}): {message}",
            int(100 * (index + within)),
            100 * count,
        )

    return report
