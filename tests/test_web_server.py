"""The web server as a managed process: start, report, stop, and clean up what it owns."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from treeeeeeeeeeeello import procs

from .conftest import OWNER, WebServer, cli, free_port


def test_background_server_is_registered_and_healthy(web_server: WebServer) -> None:
    assert web_server.get("/healthz").json()["ok"] is True
    proc = procs.get(web_server.name)
    assert proc is not None and proc.owner == OWNER and proc.port == web_server.port
    assert proc.data_dir == str(web_server.data_dir.resolve())


def test_second_background_start_reuses_the_running_server(web_server: WebServer) -> None:
    before = procs.get(web_server.name)
    result = cli("serve", "--background", "--port", str(web_server.port),
                 config=web_server.config, data_dir=web_server.data_dir)
    assert result.returncode == 0, result.stderr
    assert procs.get(web_server.name).pid == before.pid


def test_jobs_page_lists_processes(web_server: WebServer) -> None:
    assert "Processes" in web_server.get("/jobs").text
    fragment = web_server.get("/procs").text
    assert web_server.name in fragment


def test_stopping_the_server_stops_what_it_owns(web_server: WebServer, tmp_path: Path) -> None:
    port = free_port()
    child = procs.spawn("test:owned-by-web", "test",
                        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
                        log_path=tmp_path / "owned.log", port=port, health_url=f"http://127.0.0.1:{port}/",
                        match="http.server", owner=web_server.name, wait_s=30)
    assert procs.stop(web_server.name)
    for _ in range(100):
        if not procs.alive(child.pid):
            break
        time.sleep(0.1)
    assert not procs.alive(child.pid), "the web server exited without stopping the process it owned"
    assert procs.get("test:owned-by-web") is None
