"""One chat model, from wherever it already runs.

A ChatSession attaches to the server at [models] base_url when one answers
there. Only when nothing does, and [models.server] is configured, it starts
its own llama-server: after a memory check, never beside another big model,
watched for memory pressure while it loads, and stopped again when the last
session using it closes. A server we merely attached to is never stopped.

Nothing connects or starts until the first request, so work answered entirely
from earlier results costs no model at all.
"""

from __future__ import annotations

import fcntl
import logging
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlparse

import httpx

from . import procs, resources
from .config import AppConfig, ChatServerConfig, ModelConfig
from .models import ModelClient, ModelError, auth_headers
from .store import connect

log = logging.getLogger("treeeeeeeeeeeello.chat")

PROC_NAME = "chat"
LOADING_WAIT_S = 120
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class ChatError(ModelError):
    pass


@dataclass(frozen=True)
class ChatSettings:
    model: ModelConfig
    data_dir: Path
    env_file: Path = Path(".env")

    @property
    def name(self) -> str:
        return self.model.chat_model or ""


def from_config(
    config: AppConfig, env_file: Path = Path(".env")
) -> ChatSettings | None:
    """The configured chat model, or None when [models] names none."""
    if config.models is None or not config.models.chat_model:
        return None
    return ChatSettings(config.models, config.data_dir, env_file)


def served_models(
    model: ModelConfig,
    env_file: Path,
    wait_s: float = LOADING_WAIT_S,
    timeout_s: float = 10,
) -> list[str] | None:
    """Model names the server at base_url offers. None: nothing is listening.
    Raises ChatError when something is there but can't be used."""
    host = urlparse(model.base_url).hostname
    if host not in LOOPBACK and not model.allow_remote:
        raise ChatError(
            f"[models] base_url points at {host}: card text would leave this machine. "
            "Set allow_remote = true to permit that."
        )
    headers, _ = auth_headers(model, env_file)
    url = model.base_url.rstrip("/") + "/models"
    deadline = time.monotonic() + wait_s
    while True:
        try:
            response = httpx.get(url, headers=headers, timeout=timeout_s)
        except httpx.ConnectError:
            return None
        except httpx.LocalProtocolError, UnicodeError:
            # The original message can quote the header, and with it the key.
            raise ChatError(
                f"chat server at {url}: the configured API key can't be sent as a header"
            ) from None
        except httpx.HTTPError as exc:
            raise ChatError(
                f"chat server at {url}: {type(exc).__name__}: {exc}"
            ) from exc
        if response.status_code != 503 or time.monotonic() > deadline:
            break
        time.sleep(1)  # llama-server answers 503 while its model loads
    if response.status_code in (401, 403):
        raise ChatError(
            f"the chat server at {model.base_url} refused the API key "
            f"(HTTP {response.status_code}); set api_key_file or api_key_env under [models]"
        )
    if response.status_code != 200:
        raise ChatError(f"chat server at {url}: HTTP {response.status_code}")
    try:
        return [m["id"] for m in response.json()["data"]]
    except ValueError, KeyError, TypeError:
        raise ChatError(f"{url} did not answer like an OpenAI-compatible API") from None


# --- our own server ---------------------------------------------------------------


@contextmanager
def _start_lock() -> Iterator[None]:
    """Only one process at a time decides to start or stop the chat server."""
    with (procs.registry_dir() / "chat.start.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def command(server: ChatServerConfig, model_name: str) -> list[str]:
    binary = server.binary or shutil.which("llama-server")
    if not binary:
        raise ChatError("llama-server not found on PATH (install llama.cpp)")
    return [
        str(binary),
        "--model",
        str(server.gguf),
        "--alias",
        model_name,
        "--host",
        "127.0.0.1",
        "--port",
        str(server.port),
        "--ctx-size",
        str(server.context),
        "--parallel",
        "1",
        "--cache-ram",
        "0",
        "--no-webui",
        *server.server_args,
    ]


def _spawn(settings: ChatSettings, server: ChatServerConfig) -> None:
    for f in resources.gguf_files(server.gguf):
        if not f.exists():
            raise ChatError(f"chat model file not found: {f}")
    need = resources.model_need(server.gguf)
    before = resources.check_start(
        f"chat model {settings.name}",
        need,
        reserve_gb=server.memory_reserve_gb,
        large=True,
    )
    log.info(
        "starting chat server: budget %.1f GB, %.1f GB available",
        need / resources.GB,
        before.available / resources.GB,
    )
    health = f"http://127.0.0.1:{server.port}/health"

    def ready() -> bool:
        if resources.pressure() == "critical":
            raise resources.ResourceError(
                f"loading {settings.name} pushed the system into critical memory "
                "pressure, so it was stopped again"
            )
        try:
            return httpx.get(health, timeout=2).status_code == 200
        except httpx.HTTPError:
            return False

    try:
        proc = procs.spawn(
            PROC_NAME,
            "chat",
            command(server, settings.name),
            log_path=settings.data_dir / "logs" / "chat.log",
            port=server.port,
            health_url=health,
            match="llama-server" if server.binary is None else str(server.binary),
            data_dir=settings.data_dir,
            wait_s=300,
            ready=ready,
        )
    except BaseException:  # Ctrl-C included: a half-loaded model must not linger
        procs.stop(PROC_NAME)
        raise
    held = next((s.rss for s in resources.model_servers() if s.pid == proc.pid), 0)
    log.info("chat server up: pid %d holds %.1f GB", proc.pid, held / resources.GB)


class ChatSession:
    """Chat requests for one piece of work. Use as a context manager."""

    def __init__(
        self,
        settings: ChatSettings,
        conn: sqlite3.Connection,
        run_id: int | None = None,
        progress: Callable[..., None] = lambda *_: None,
    ):
        self.settings, self.conn, self.run_id = settings, conn, run_id
        self.progress = progress
        self._client: ModelClient | None = None
        self._use: IO[str] | None = None  # shared lock held while using our own server

    @property
    def model(self) -> str:
        return self.settings.name

    def __enter__(self) -> ChatSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _connect(self) -> ModelClient:
        s = self.settings
        served = served_models(s.model, s.env_file)
        if served is not None:
            if s.name not in served:
                raise ChatError(
                    f"the server at {s.model.base_url} offers {served}, not {s.name!r}; "
                    "set chat_model under [models] to one of those"
                )
            self.progress(f"using the running chat server at {s.model.base_url}")
            return ModelClient(s.model, self.conn, self.run_id, s.env_file)
        server = s.model.server
        if server is None:
            raise ChatError(
                f"no chat server is running at {s.model.base_url}, and no [models.server] "
                "is configured to start one"
            )
        self.progress(f"no chat server at {s.model.base_url}; starting {s.name}")
        try:
            with _start_lock():
                running = procs.get(PROC_NAME)
                if running is None or not running.healthy():
                    _spawn(s, server)
                self._use = (procs.registry_dir() / "chat.use.lock").open("w")
                fcntl.flock(self._use, fcntl.LOCK_SH)
        except (resources.ResourceError, procs.ProcError) as exc:
            raise ChatError(str(exc)) from exc
        own = replace(
            s.model,
            base_url=f"http://127.0.0.1:{server.port}/v1",
            api_key_env=None,
            api_key_file=None,
        )
        return ModelClient(own, self.conn, self.run_id, s.env_file)

    def ask(
        self,
        messages: list[dict[str, str]],
        card_ids: list[str],
        purpose: str,
        **options: Any,
    ) -> tuple[int, str]:
        """(call id, answer). If the server went away or failed, connect afresh
        (which may start our own) and ask once more."""
        for attempt in (1, 2):
            if self._client is None:
                self._client = self._connect()
            try:
                return self._client.chat(messages, card_ids, purpose, **options)
            except ModelError as exc:
                gone = exc.status is None or exc.status >= 500
                if not gone or attempt == 2 or not exc.failed_request:
                    raise
                self.progress(f"{exc}; reconnecting")
                self.close()
        raise AssertionError("unreachable")

    def close(self) -> None:
        """Let go of the server; stop it if we started it and nobody else uses it."""
        self._client = None
        if self._use is None:
            return
        handle, self._use = self._use, None
        with _start_lock(), handle:
            fcntl.flock(handle, fcntl.LOCK_UN)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # another session is still using it and will stop it
            procs.stop(PROC_NAME)


# --- what it would do, and a test ---------------------------------------------------

STATUS_TIMEOUT_S = 3
TEST_PROMPT = "Reply with one word: ready"


def key_source(model: ModelConfig) -> str | None:
    """Where the API key is read from, never the key itself."""
    if model.api_key_file:
        return f"file {model.api_key_file}"
    return f"variable {model.api_key_env}" if model.api_key_env else None


def status(config: AppConfig, env_file: Path = Path(".env")) -> dict[str, Any]:
    """What a chat request would meet right now. Starts nothing; asks the server
    at base_url only for its model names.

    `state`: not configured | attached | own server running | would start |
    would be refused | unusable. `guard` is the memory guard's answer to starting
    our own server now (None when there is none to start)."""
    settings = from_config(config, env_file)
    memory = resources.overview()
    out: dict[str, Any] = {
        "state": "not configured",
        "detail": "no chat_model under [models]",
        "fix": "",
        "model": None,
        "base_url": None,
        "api_key": None,
        "served": None,
        "own_server": None,
        "guard": None,
        "memory": memory,
    }
    if settings is None:
        return out
    model, server = settings.model, settings.model.server
    out |= {
        "model": settings.name,
        "base_url": model.base_url,
        "api_key": key_source(model),
    }
    missing: list[Path] = []
    if server is not None:
        missing = [f for f in resources.gguf_files(server.gguf) if not f.exists()]
        running = procs.get(PROC_NAME)
        out["own_server"] = {
            "gguf": str(server.gguf),
            "missing": [str(f) for f in missing],
            "port": server.port,
            "context": server.context,
            "need_gb": None
            if missing
            else round(resources.model_need(server.gguf) / resources.GB, 1),
            "pid": running.pid if running else None,
            "healthy": running.healthy() if running else None,
        }
        if not missing:
            out["guard"] = resources.decision(
                f"chat model {settings.name}",
                resources.model_need(server.gguf),
                reserve_gb=server.memory_reserve_gb,
                large=True,
            )

    def is_(state: str, detail: str, fix: str = "") -> dict[str, Any]:
        return out | {"state": state, "detail": detail, "fix": fix}

    try:
        served = served_models(model, env_file, wait_s=0, timeout_s=STATUS_TIMEOUT_S)
    except ModelError as exc:
        return is_("unusable", str(exc), "check [models] in the config")
    out["served"] = served
    if served is not None:
        detail = f"running at {model.base_url}, serving {', '.join(served)}"
        if settings.name in served:
            return is_("attached", detail)
        return is_("unusable", detail, "set chat_model to a model it serves")
    if server is None:
        return is_(
            "unusable",
            f"nothing is running at {model.base_url}",
            "start that server, or configure [models.server]",
        )
    if out["own_server"]["healthy"]:
        return is_(
            "own server running",
            f"started by this project on port {server.port}, stops with its last user",
        )
    if missing:
        return is_("unusable", f"model file missing: {missing[0]}")
    if not out["guard"]["allowed"]:
        return is_("would be refused", out["guard"]["reason"])
    return is_(
        "would start",
        "not running; would start here on first use, budgeting "
        f"{out['own_server']['need_gb']} GB",
    )


def test(
    settings: ChatSettings | None,
    conn: sqlite3.Connection,
    progress: Callable[..., None] = lambda *_: None,
) -> dict[str, Any]:
    """Ask one tiny fixed question, with no card data, the way real work asks:
    attached to the running server, or on our own after the memory guard."""
    if settings is None:
        raise ChatError("no chat model is configured ([models] chat_model)")
    started = time.perf_counter()
    with ChatSession(settings, conn, progress=progress) as session:
        call_id, answer = session.ask(
            [{"role": "user", "content": TEST_PROMPT}],
            [],
            "chat test",
            temperature=0,
            max_tokens=512,  # room for a reasoning model to think first
        )
        total = time.perf_counter() - started
    [latency] = conn.execute(
        "SELECT duration_ms FROM model_calls WHERE id = ?", (call_id,)
    ).fetchone()
    progress(f"answered in {latency:.0f} ms: {answer[:200] or '(empty answer)'}")
    return {
        "model": settings.name,
        "prompt": TEST_PROMPT,
        "answer": answer,
        "latency_ms": latency,
        "total_s": round(total, 1),
        "call": call_id,
    }


def operations(_ctx: Any) -> list[Any]:
    """The chat model's operator actions (listed in operations.PROVIDERS)."""
    from .operations import Operation  # operations imports this module

    def run(ctx: Any, progress: Callable[..., None]) -> dict[str, Any]:
        conn = connect(ctx.config.db_path, check_same_thread=False)
        try:
            return test(from_config(ctx.config, ctx.env_file), conn, progress)
        finally:
            conn.close()

    return [
        Operation(
            "chat-test",
            "test the chat model",
            "Send one tiny fixed prompt, with no card data, and show the answer and its "
            "latency. If no chat server is running, this may start the configured one "
            "(after the memory check) and stops it again",
            run,
            label="Test the chat model",
            group="chat model",
        )
    ]
