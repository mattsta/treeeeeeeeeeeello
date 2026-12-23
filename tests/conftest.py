"""Test infrastructure: every process a test starts goes through the process
registry, isolated per test session, and is stopped when the session ends.

- The registry lives in a session temp dir (TREEEEEEEEEEEELLO_STATE_DIR), so tests
  never see or touch the developer's real servers.
- Everything is owned by "pytest-<pid>"; the session sweep stops whatever is
  still registered and fails the run if anything had to be cleaned up there.
- `web_server` runs the real `serve --background` on a free port against a
  fresh store in a temp data dir.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from treeeeeeeeeeeello import procs
from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.store import Store

OWNER = f"pytest-{os.getpid()}"


@pytest.fixture(scope="session", autouse=True)
def isolated_registry(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    state = tmp_path_factory.mktemp("state")
    saved = {
        k: os.environ.get(k) for k in ("TREEEEEEEEEEEELLO_STATE_DIR", procs.OWNER_ENV)
    }
    os.environ["TREEEEEEEEEEEELLO_STATE_DIR"] = str(state)
    os.environ[procs.OWNER_ENV] = OWNER
    yield state
    leftovers = procs.stop_many(procs.all_procs())
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    assert not leftovers, (
        f"processes left running by tests (stopped by the session sweep): {leftovers}"
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class WebServer:
    name: str
    port: int
    url: str
    data_dir: Path
    config: Path

    def get(self, path: str, **kw) -> httpx.Response:
        return httpx.get(self.url + path, timeout=30, **kw)

    def post(self, path: str, **kw) -> httpx.Response:
        return httpx.post(self.url + path, timeout=30, **kw)


def cli(*args: str, config: Path, data_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "treeeeeeeeeeeello",
            "--config",
            str(config),
            "--data-dir",
            str(data_dir),
            *args,
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=120,
    )


@pytest.fixture
def web_server(tmp_path: Path) -> Iterator[WebServer]:
    """The real web server, started as a managed background process on a free port."""
    data_dir = tmp_path / "data"
    Store(AppConfig(path=None, data_dir=data_dir).db_path).conn.close()
    config = tmp_path / "workspaces.config.toml"
    config.write_text('[settings]\ndata_dir = "data"\n')
    port = free_port()
    result = cli(
        "serve", "--background", "--port", str(port), config=config, data_dir=data_dir
    )
    assert result.returncode == 0, result.stdout + result.stderr
    server = WebServer(
        name=f"web:{port}",
        port=port,
        url=f"http://127.0.0.1:{port}",
        data_dir=data_dir,
        config=config,
    )
    try:
        yield server
    finally:
        procs.stop(server.name)
