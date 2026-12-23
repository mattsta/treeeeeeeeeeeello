"""`jobs list | show | cancel | watch` against a web server."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from click.testing import Result
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from treeeeeeeeeeeello.cli import app
from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.jobs import JobQueue
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web import create_app

from .conftest import WebServer, cli

URL = "http://testserver"


def run(*args: str) -> Result:
    return CliRunner().invoke(app, ["jobs", *args, "--url", URL])


@pytest.fixture
def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[JobQueue]:
    """The job queue of an in-process server that the commands talk to."""
    config = AppConfig(path=None, data_dir=tmp_path)
    Store(config.db_path).close()
    web_app = create_app(config)
    with TestClient(web_app, base_url=URL) as client:

        def request(method: str, url: str, params: dict, timeout: float):
            return client.request(method, url, params=params)

        monkeypatch.setattr(httpx, "request", request)
        yield web_app.state.jobs


def slow(release: threading.Event):
    def work(jc) -> str:
        while not release.wait(0.02):
            jc.progress("working", 1, 4)
        return "ok"

    return work


def wait_for(job, status: str) -> None:
    deadline = time.monotonic() + 10
    while job.status != status and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.status == status


def test_list_show_and_cancel(jobs: JobQueue) -> None:
    release = threading.Event()
    try:
        first = jobs.submit("build", "a", "first board", slow(release))
        second = jobs.submit("build", "b", "second board", slow(release))
        wait_for(first, "running")
        listed = json.loads(run("list", "--json").stdout)
        assert [j["title"] for j in listed] == ["second board", "first board"]
        shown = json.loads(run("show", str(first.id), "--json").stdout)
        assert shown["status"] == "running" and shown["steps"]
        assert "first board" in run("show", str(first.id)).output
        assert "cancelled" in run("cancel", str(second.id)).output
        assert second.status == "cancelled"
        assert "command line" in second.message
        assert "next step" in run("cancel", str(first.id)).output
        wait_for(first, "cancelled")
    finally:
        release.set()
    late = run("cancel", str(first.id))
    assert late.exit_code == 1 and "already finished" in late.output
    missing = run("show", "99")
    assert missing.exit_code == 1 and "no job #99" in missing.output


def test_watch_follows_until_done(jobs: JobQueue) -> None:
    assert "no unfinished jobs" in run("watch").output
    release = threading.Event()
    job = jobs.submit("build", "a", "a board", slow(release))
    timer = threading.Timer(0.5, release.set)
    timer.start()
    watched = run("watch", "--interval", "0.1")
    timer.join()
    assert watched.exit_code == 0, watched.output
    assert "25.0%" in watched.output and "done" in watched.output.splitlines()[-1]
    lines = run("watch", str(job.id), "--json").stdout.splitlines()
    assert [json.loads(line)["status"] for line in lines] == ["done"]


def test_watch_fails_with_the_job(jobs: JobQueue) -> None:
    def broken(jc) -> None:
        raise RuntimeError("no such model")

    job = jobs.submit("build", "x", "a broken board", broken)
    wait_for(job, "failed")
    result = run("watch", str(job.id))
    assert result.exit_code == 1 and "no such model" in result.output
    assert "Traceback" in run("show", str(job.id)).output


def test_the_server_is_found_by_data_dir(web_server: WebServer, tmp_path: Path) -> None:
    here = {"config": web_server.config, "data_dir": web_server.data_dir}
    web_server.post("/ops/checkpoint")
    listed = cli("jobs", "list", "--json", **here)
    assert listed.returncode == 0, listed.stderr
    assert len(json.loads(listed.stdout)) == 1
    other = cli(
        "jobs", "list", config=web_server.config, data_dir=tmp_path / "elsewhere"
    )
    assert other.returncode == 1 and "no web server is running" in other.stderr
    dead = cli("jobs", "list", "--url", "http://127.0.0.1:9", **here)
    assert dead.returncode == 1 and "no answer from" in dead.stderr
