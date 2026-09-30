"""The process registry: start, track, refuse, recover and stop."""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import pytest

from treeeeeeeeeeeello import procs

from .conftest import OWNER, free_port


def http_server(tmp_path: Path, name: str = "test:http", **kw) -> procs.Proc:
    port = free_port()
    return procs.spawn(
        name,
        "test",
        [
            sys.executable,
            "-m",
            "http.server",
            str(port),
            "--bind",
            "127.0.0.1",
            "--directory",
            str(tmp_path),
        ],
        log_path=tmp_path / f"{name.replace(':', '-')}.log",
        port=port,
        health_url=f"http://127.0.0.1:{port}/",
        match="http.server",
        wait_s=30,
        **kw,
    )


def test_spawn_records_and_stop_removes(tmp_path: Path) -> None:
    proc = http_server(tmp_path)
    assert proc.healthy() is True
    assert proc.owner == OWNER
    assert [p.name for p in procs.all_procs()] == ["test:http"]
    assert procs.listeners(proc.port) == [proc.pid]

    assert procs.stop("test:http") is True
    assert not procs.alive(proc.pid)
    assert procs.get("test:http") is None
    assert procs.stop("test:http") is False


def test_spawn_is_idempotent(tmp_path: Path) -> None:
    first = http_server(tmp_path)
    again = procs.spawn(
        "test:http", "test", ["unused"], log_path=tmp_path / "unused.log"
    )
    assert again.pid == first.pid
    procs.stop("test:http")


def test_port_held_by_a_stranger_is_refused_not_killed(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        with pytest.raises(procs.ProcError, match=f"port {port} is already in use"):
            procs.spawn(
                "test:clash",
                "test",
                [sys.executable, "-m", "http.server", str(port)],
                log_path=tmp_path / "clash.log",
                port=port,
            )
        assert procs.get("test:clash") is None
        # the stranger (this test process) still listens
        assert procs.listeners(port)


def test_exit_while_starting_reports_log_tail(tmp_path: Path) -> None:
    with pytest.raises(procs.ProcError, match=r"exited with status 3(.|\n)*boom"):
        procs.spawn(
            "test:dies",
            "test",
            [sys.executable, "-c", "print('boom', flush=True); raise SystemExit(3)"],
            log_path=tmp_path / "dies.log",
            ready=lambda: False,
            wait_s=10,
        )
    assert procs.get("test:dies") is None


def test_never_healthy_is_stopped_again(tmp_path: Path) -> None:
    with pytest.raises(
        procs.ProcError, match="not healthy after 1s, so it was stopped again"
    ):
        procs.spawn(
            "test:stuck",
            "test",
            ["sleep", "300"],
            log_path=tmp_path / "stuck.log",
            ready=lambda: False,
            wait_s=1,
        )
    assert procs.get("test:stuck") is None
    assert not [p for p in procs.all_procs() if p.name == "test:stuck"]


def test_stop_kills_the_whole_process_group(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    procs.spawn(
        "test:group",
        "test",
        ["/bin/sh", "-c", f"sleep 300 & echo $! > {child_pid_file}; wait"],
        log_path=tmp_path / "group.log",
        match="sleep 300",
        ready=child_pid_file.exists,
        wait_s=10,
    )
    child = int(child_pid_file.read_text())
    assert procs.alive(child)
    procs.stop("test:group")
    for _ in range(50):
        if not procs.alive(child):
            break
        time.sleep(0.1)
    assert not procs.alive(child), "the shell's child outlived stop()"


def test_dead_and_recycled_pids_are_pruned(tmp_path: Path) -> None:
    dead = procs.spawn(
        "test:short",
        "test",
        ["sleep", "0.2"],
        log_path=tmp_path / "short.log",
        match="sleep",
    )
    time.sleep(0.6)
    assert procs.get(dead.name) is None
    # A live pid that runs something else (pid reuse) is not ours.
    procs.record(
        procs.Proc(
            name="test:reused",
            kind="test",
            pid=procs.os.getpid(),
            command=["x"],
            match="definitely-not-this-program",
        )
    )
    assert procs.get("test:reused") is None
    assert not procs._path("test:reused").exists()


def test_owner_gone_is_flagged(tmp_path: Path) -> None:
    http_server(tmp_path, name="test:owned", owner="web:1")
    rows, _ = procs.summary()
    assert rows[0]["owner_gone"] is True
    assert procs.stop_many(procs.all_procs(owner="web:1")) == ["test:owned"]
