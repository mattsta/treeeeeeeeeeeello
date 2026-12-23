"""Run one llama.cpp `llama-server --embeddings` per profile, locally.

Processes are started, tracked and stopped through the process registry
(`procs`), one record per profile ("embed:<profile>") whatever data dir started
it, and log to <data_dir>/logs/embed-<profile>.log. The server errors on
over-length input rather than truncating, and batch sizes are set to the
profile's context so any input that fits the context fits one batch (llama.cpp
embeds in one ubatch).
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import httpx

from .. import procs, resources
from ..models import ModelError
from .profiles import EmbeddingProfile

log = logging.getLogger("treeeeeeeeeeeello.embed")


class ServerError(ModelError):
    pass


def proc_name(profile: EmbeddingProfile) -> str:
    return f"embed:{profile.name}"


def log_file(data_dir: Path, profile: EmbeddingProfile) -> Path:
    return data_dir / "logs" / f"embed-{profile.name}.log"


def command(profile: EmbeddingProfile, extra: tuple[str, ...] = ()) -> list[str]:
    binary = shutil.which("llama-server")
    if not binary:
        raise ServerError("llama-server not found on PATH (install llama.cpp)")
    cmd = [
        binary,
        "-m",
        str(profile.gguf),
        "--embeddings",
        "--host",
        "127.0.0.1",
        "--port",
        str(profile.port),
        "-c",
        str(profile.context),
        "-b",
        str(profile.context),
        "-ub",
        str(profile.context),
        "--no-webui",
    ]
    if profile.pooling:
        cmd += ["--pooling", profile.pooling]
    cmd += [*profile.server_args, *extra]
    return cmd


def health_url(profile: EmbeddingProfile) -> str:
    return f"http://127.0.0.1:{profile.port}/health"


def healthy(profile: EmbeddingProfile) -> bool:
    try:
        return httpx.get(health_url(profile), timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def _adopt_unregistered(data_dir: Path, profile: EmbeddingProfile) -> procs.Proc | None:
    """A llama-server for this very model holding the profile's port without a
    record (started before the registry, or its record was lost): record it. Only one
    we started (procs.is_ours): a stranger's server must never become ours to stop."""
    for pid in procs.listeners(profile.port):
        cmd = procs.command_line(pid) or ""
        if (
            "--embeddings" in cmd
            and str(profile.gguf) in cmd
            and procs.is_ours(pid, cmd)
        ):
            log.info(
                "adopting unregistered llama-server pid %d for %s", pid, profile.name
            )
            return procs.adopt(
                proc_name(profile),
                "embed",
                pid,
                port=profile.port,
                health_url=health_url(profile),
                match="llama-server",
                data_dir=data_dir,
                log_path=log_file(data_dir, profile),
            )
    return None


def running_pid(data_dir: Path | None, profile: EmbeddingProfile) -> int | None:
    proc = procs.get(proc_name(profile))
    if proc is None and data_dir is not None:
        proc = _adopt_unregistered(data_dir, profile)
    return proc.pid if proc else None


def start(
    data_dir: Path,
    profile: EmbeddingProfile,
    wait_s: float = 120,
    extra: tuple[str, ...] = (),
) -> int:
    if not profile.gguf.exists():
        raise ServerError(f"{profile.name}: model file not found: {profile.gguf}")
    if (pid := running_pid(data_dir, profile)) and healthy(profile):
        return pid
    try:
        resources.check_start(profile.name, resources.model_need(profile.gguf))
        return procs.spawn(
            proc_name(profile),
            "embed",
            command(profile, extra),
            log_path=log_file(data_dir, profile),
            port=profile.port,
            health_url=health_url(profile),
            match="llama-server",
            data_dir=data_dir,
            wait_s=wait_s,
        ).pid
    except (procs.ProcError, resources.ResourceError) as exc:
        raise ServerError(str(exc)) from exc


def stop(data_dir: Path | None, profile: EmbeddingProfile) -> bool:
    running_pid(
        data_dir, profile
    )  # adopts an unregistered server of ours so it can be stopped
    return procs.stop(proc_name(profile))


def restart(data_dir: Path, profile: EmbeddingProfile) -> int:
    """Stop the profile's llama-server and start a fresh one. Clears any bad state
    the server is in."""
    stop(data_dir, profile)
    return start(data_dir, profile)


def tokenize_count(profile: EmbeddingProfile, text: str) -> int:
    """Exact token count with the model's own tokenizer (llama-server /tokenize)."""
    response = httpx.post(
        f"http://127.0.0.1:{profile.port}/tokenize", json={"content": text}, timeout=30
    )
    response.raise_for_status()
    return len(response.json()["tokens"])
