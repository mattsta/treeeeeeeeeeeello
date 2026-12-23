"""Processes on the web (logs, stop by owner, orphans), and which stray is ours."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from treeeeeeeeeeeello import model_tools, procs
from treeeeeeeeeeeello.config import AppConfig, ChatServerConfig, ModelConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web.app import create_app

from .conftest import free_port
from .test_embedding_tools import finish

LISTEN = (
    "import socket, sys, time; s = socket.socket(); "
    "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); "
    "print('<script>alert(1)</script>', flush=True); time.sleep(300)"
)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    """A chat server is configured; its port is where the strays below listen, and the
    only one looked at: these tests stop strays, and the real app may be running."""
    server = ChatServerConfig(gguf=tmp_path / "m.gguf", port=free_port())
    monkeypatch.setattr(model_tools, "known_ports", lambda *_: [server.port])
    model = ModelConfig("http://127.0.0.1:9/v1", chat_model="m", server=server)
    config = AppConfig(path=None, data_dir=tmp_path / "data", models=model)
    with Store(config.db_path) as store:
        LocalLayer(store.conn, actor="test")
    return config


@pytest.fixture
def listener(config: AppConfig) -> Iterator:
    """Start a listener on the chat port, with any extra arguments and log file."""

    def start(log: Path, *extra: str, name: str = "test:chat", **kw) -> procs.Proc:
        port = config.models.server.port
        return procs.spawn(
            name,
            "test",
            [sys.executable, "-c", LISTEN, str(port), *extra],
            log_path=log,
            port=port,
            match=str(port),
            ready=lambda: bool(procs.listeners(port)),
            **kw,
        )

    started: list[procs.Proc] = []

    def tracked(*args, **kw) -> procs.Proc:
        started.append(start(*args, **kw))
        return started[-1]

    yield tracked
    for proc in started:  # a test may have dropped the record on purpose
        if procs.is_live(proc):
            procs.record(proc)
        procs.stop(proc.name)


def strays(config: AppConfig) -> list[int]:
    return [pid for _, pid, _ in procs.orphans(model_tools.known_ports(config))]


def test_a_lost_chat_server_is_an_orphan(config, listener) -> None:
    proc = listener(config.data_dir / "logs" / "chat.log", "--model", "/x/m.gguf")
    assert strays(config) == []  # registered: not an orphan
    procs.forget(proc.name)
    assert strays(config) == [proc.pid]
    stopped = procs.stop_orphans(model_tools.known_ports(config))
    assert [pid for _, pid, _ in stopped] == [proc.pid] and not procs.alive(proc.pid)


def test_another_projects_model_server_is_never_claimed(
    config, listener, tmp_path: Path
) -> None:
    """Same port, same model file (even inside our data dir), same options, and a log
    of the same name: only the log's place in one of our data dirs would make it ours."""
    ours = f"{config.data_dir}/treeeeeeeeeeeello/m.gguf"
    log = tmp_path / "other" / "logs" / "chat.log"
    proc = listener(log, "--model", ours, "--embeddings", "llama-server")
    procs.forget(proc.name)
    assert procs.listeners(proc.port) == [proc.pid]
    assert strays(config) == []
    assert procs.stop_orphans(model_tools.known_ports(config)) == []
    assert procs.alive(proc.pid)


def test_logs_are_escaped_and_only_by_registered_name(config, listener) -> None:
    secret = config.data_dir.parent / "outside.json"
    secret.write_text("private")
    listener(config.data_dir / "logs" / "x.log", "--api-key", "hush")
    with TestClient(create_app(config)) as web:
        for _ in range(50):
            page = web.get("/procs/test:chat/logs").text
            if "alert(1)" in page:
                break
            time.sleep(0.1)
        assert "&lt;script&gt;alert(1)" in page and "<script>alert" not in page
        assert "hush" not in page
        for name in ("nope", str(secret), "../../outside", "test_chat"):
            response = web.get(f"/procs/{name}/logs")
            assert response.status_code == 404 and "private" not in response.text
        assert web.get("/procs/test:chat/logs?lines=0").status_code == 422


def test_stop_by_owner_and_orphans_from_the_web(config, listener) -> None:
    with TestClient(create_app(config)) as web:
        proc = listener(config.data_dir / "logs" / "x.log", owner="web:1")
        table = web.get("/procs").text
        assert "owner gone" in table and "/procs/stop?owner=web%3A1" in table
        job = finish(web, web.post("/procs/stop?owner=web:1"))
        assert "test:chat" in str(job["steps"]) and not procs.alive(proc.pid)
        assert "finished" in web.get(f"/procs?job={job['id']}").text

        proc = listener(config.data_dir / "logs" / "x.log")
        procs.forget(proc.name)
        assert f"pid {proc.pid}" in web.get("/procs").text
        finish(web, web.post("/procs/stop?orphans=true"))
        assert not procs.alive(proc.pid)
        assert web.post("/procs/stop").status_code == 400


def test_the_web_server_does_not_stop_itself(config) -> None:
    procs.register_self("test:self", "test", owner="somebody")
    try:
        with TestClient(create_app(config)) as web:
            assert "/procs/stop?owner=somebody" not in web.get("/procs").text
            assert web.post("/procs/test:self/stop").status_code == 400
            job = finish(web, web.post("/procs/stop?owner=somebody"))
            assert "nothing was running" in str(job["steps"])
            assert procs.get("test:self") is not None
    finally:
        procs.forget("test:self")


def test_read_only_shows_logs_but_stops_nothing(config, listener) -> None:
    listener(config.data_dir / "logs" / "x.log")
    with TestClient(create_app(config, read_only=True)) as web:
        table = web.get("/procs").text
        assert "/procs/test%3Achat/logs" in table and "hx-post" not in table
        assert web.post("/procs/test:chat/stop").status_code == 403
