"""Job lanes: model work never waits behind a long compute job."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from treeeeeeeeeeeello.jobs import JobQueue, lane_of
from treeeeeeeeeeeello.store import Store


def wait(job, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not job.finished and time.monotonic() < deadline:
        time.sleep(0.02)


def test_lanes_run_independently(tmp_path: Path) -> None:
    Store(tmp_path / "s.sqlite3").close()
    jobs = JobQueue(tmp_path / "s.sqlite3")
    release = threading.Event()
    slow = jobs.submit(
        "explore",
        "slow",
        "long clustering",
        lambda jc: release.wait(10) and "clustered",
    )
    queued_behind = jobs.submit("build", "build", "board build", lambda jc: "built")
    fast = jobs.submit("similar", "fast", "similar cards", lambda jc: "similar")
    wait(fast)
    assert (
        fast.status == "done" and fast.result == "similar"
    )  # the model lane did not wait
    assert (
        slow.status == "running" and queued_behind.status == "queued"
    )  # same lane: in order
    assert jobs.ahead_of(queued_behind) == 1 and jobs.ahead_of(fast) == 0
    assert jobs.lanes()["compute"] == {"queued": 1, "running": "long clustering"}
    release.set()
    wait(queued_behind)
    assert (slow.result, queued_behind.result) == ("clustered", "built")


def test_lane_of_kinds() -> None:
    assert [
        lane_of(k)
        for k in (
            "similar",
            "search",
            "eval",
            "embed",
            "explore",
            "build",
            "sweep",
            "ops",
        )
    ] == ["model", "model", "model", "model", "compute", "compute", "compute", "ops"]
