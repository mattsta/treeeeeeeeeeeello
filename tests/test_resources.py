"""The memory guard, and the chat server we start ourselves (a stand-in process)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from treeeeeeeeeeeello import procs, resources
from treeeeeeeeeeeello.chat import PROC_NAME, ChatError, ChatSession, ChatSettings
from treeeeeeeeeeeello.config import ChatServerConfig, ModelConfig
from treeeeeeeeeeeello.resources import GB, Memory, ModelServer, ResourceError
from treeeeeeeeeeeello.store import Store

from .conftest import free_port

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   100000.
Pages inactive:                              3000000.
Pages speculative:                             20000.
File-backed pages:                           2000000.
"""

# Speaks just enough of llama-server: /health, /v1/models and chat completions.
STAND_IN = """#!{python}
import json, sys
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer  # HTTPServer looks up its own name: slow
args = dict(zip(sys.argv[1::1], sys.argv[2::1]))
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self.out({{"data": [{{"id": args["--alias"]}}]}})
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.out({{"choices": [{{"message": {{"content": "hello"}}}}]}})
TCPServer.allow_reuse_address = True
TCPServer(("127.0.0.1", int(args["--port"])), H).serve_forever()
"""


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch):
    """Pretend memory and model servers: set(available GB, pressure, server GBs)."""

    def set_(available: float, pressure: str = "normal", servers: tuple = ()) -> None:
        now = Memory(100 * GB, int(available * GB), pressure)
        running = [ModelServer(4242, int(s * GB), "llama-server -m x") for s in servers]
        monkeypatch.setattr(resources, "memory", lambda: now)
        monkeypatch.setattr(resources, "pressure", lambda: pressure)
        monkeypatch.setattr(resources, "model_servers", lambda: running)

    return set_


def test_available_memory_excludes_models_in_use() -> None:
    page = 16384
    assert resources.darwin_available(VM_STAT, 0) == 2_120_000 * page
    used = 1_500_000 * page
    assert resources.darwin_available(VM_STAT, used) == 620_000 * page
    assert resources.darwin_available(VM_STAT, 99 * used) == 120_000 * page


def test_a_busy_model_is_not_subtracted_twice() -> None:
    """Counters measured on one machine with the same 20 GB model idle, then busy
    (its pages move from the file cache to wired memory)."""
    line = "page size of 16384 bytes\nPages free: {}.\nPages speculative: {}.\nPages inactive: {}.\nPages wired down: {}.\nFile-backed pages: {}.\n"
    idle = line.format(112113, 32566, 3282019, 437479, 2662368)
    busy = line.format(71495, 101606, 2622839, 1658350, 1554530)
    held = 20 * GB
    a, b = (resources.darwin_available(v, held) / GB for v in (idle, busy))
    assert 25 < a < 27 and 26 < b < 29


def test_real_measurement_is_plausible() -> None:
    now = resources.memory()
    assert now is not None and 0 < now.available < now.total


def test_need_counts_every_shard(tmp_path: Path) -> None:
    for i, size in ((1, 10), (2, 5)):
        (tmp_path / f"m-0000{i}-of-00002.gguf").write_bytes(b"x" * size)
    first = tmp_path / "m-00001-of-00002.gguf"
    assert resources.model_need(first) == 15 + resources.OVERHEAD_BYTES


def test_start_is_refused_when_it_would_not_fit(machine) -> None:
    machine(available=40)
    resources.check_start("m", 30 * GB)  # leaves exactly the 10% reserve
    with pytest.raises(ResourceError, match="must stay free"):
        resources.check_start("m", 31 * GB)
    with pytest.raises(ResourceError, match="must stay free"):
        resources.check_start("m", 20 * GB, reserve_gb=25)
    machine(available=90, pressure="warning")
    with pytest.raises(ResourceError, match="memory pressure"):
        resources.check_start("m", GB)


def test_never_two_big_models(machine) -> None:
    machine(available=90, servers=(20,))
    with pytest.raises(ResourceError, match="two big models"):
        resources.check_start("m", 10 * GB, large=True)
    resources.check_start("small", GB)
    machine(available=90, servers=(0.5,))
    resources.check_start("m", 10 * GB, large=True)


@pytest.fixture
def session(tmp_path: Path, machine):
    machine(available=90)
    binary = tmp_path / "stand-in-server"
    binary.write_text(STAND_IN.format(python=sys.executable))
    binary.chmod(0o755)
    gguf = tmp_path / "m.gguf"
    gguf.write_bytes(b"x")
    server = ChatServerConfig(gguf=gguf, port=free_port(), binary=binary)
    model = ModelConfig(
        base_url=f"http://127.0.0.1:{free_port()}/v1", chat_model="own", server=server
    )
    store = Store(tmp_path / "store.sqlite3")
    yield lambda: ChatSession(ChatSettings(model, tmp_path), store.conn)
    store.conn.close()


def ask(chat: ChatSession) -> str:
    return chat.ask([{"role": "user", "content": "hi"}], [], "test")[1]


def test_own_server_starts_on_first_use_and_stops_with_the_last_user(session) -> None:
    with session() as first:
        assert procs.get(PROC_NAME) is None  # nothing asked, nothing started
        assert ask(first) == "hello"
        started = procs.get(PROC_NAME)
        assert started is not None
        with session() as second:
            assert ask(second) == "hello"
            again = procs.get(PROC_NAME)
            assert again is not None and again.pid == started.pid
        assert procs.get(PROC_NAME) is not None  # the first session still uses it
    assert procs.get(PROC_NAME) is None


def test_own_server_is_not_started_without_room(session, machine) -> None:
    machine(available=5)
    with session() as chat, pytest.raises(ChatError, match="must stay free"):
        ask(chat)
    assert procs.get(PROC_NAME) is None


def test_critical_pressure_while_loading_stops_it_again(session, monkeypatch) -> None:
    monkeypatch.setattr(resources, "pressure", lambda: "critical")
    with session() as chat, pytest.raises(ChatError, match="critical memory"):
        ask(chat)
    assert procs.get(PROC_NAME) is None
