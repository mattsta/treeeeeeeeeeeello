"""Run one llama.cpp `llama-server --embeddings` per profile, locally.

Processes are tracked with pid files under <data_dir>/run and log to
<data_dir>/logs/<profile>.log. The server errors on over-length input rather
than truncating, and batch sizes are set to the profile's context so any
input that fits the context fits one batch (llama.cpp embeds in one ubatch).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import httpx

from .profiles import EmbeddingProfile


class ServerError(RuntimeError):
    pass


def _pid_file(data_dir: Path, profile: EmbeddingProfile) -> Path:
    return data_dir / "run" / f"embed-{profile.name}.pid"


def log_file(data_dir: Path, profile: EmbeddingProfile) -> Path:
    return data_dir / "logs" / f"embed-{profile.name}.log"


def command(profile: EmbeddingProfile, extra: tuple[str, ...] = ()) -> list[str]:
    binary = shutil.which("llama-server")
    if not binary:
        raise ServerError("llama-server not found on PATH (install llama.cpp)")
    cmd = [binary, "-m", str(profile.gguf), "--embeddings", "--host", "127.0.0.1", "--port", str(profile.port),
           "-c", str(profile.context), "-b", str(profile.context), "-ub", str(profile.context), "--no-webui"]
    if profile.pooling:
        cmd += ["--pooling", profile.pooling]
    cmd += [*profile.server_args, *extra]
    return cmd


def healthy(profile: EmbeddingProfile) -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{profile.port}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def running_pid(data_dir: Path, profile: EmbeddingProfile) -> int | None:
    path = _pid_file(data_dir, profile)
    if not path.exists():
        return None
    pid = int(path.read_text().strip() or 0)
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        path.unlink(missing_ok=True)
        return None


def start(data_dir: Path, profile: EmbeddingProfile, wait_s: float = 120, extra: tuple[str, ...] = ()) -> int:
    if not profile.gguf.exists():
        raise ServerError(f"{profile.name}: model file not found: {profile.gguf}")
    if (pid := running_pid(data_dir, profile)) and healthy(profile):
        return pid
    for sub in ("run", "logs"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)
    log = log_file(data_dir, profile).open("a")
    cmd = command(profile, extra)
    log.write(f"\n# started {time.strftime('%Y-%m-%d %H:%M:%S')}: {' '.join(cmd)}\n")
    log.flush()
    process = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _pid_file(data_dir, profile).write_text(str(process.pid))
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ServerError(f"{profile.name}: llama-server exited ({process.returncode}); see {log.name}")
        if healthy(profile):
            return process.pid
        time.sleep(0.5)
    raise ServerError(f"{profile.name}: not healthy after {wait_s:.0f}s; see {log.name}")


def stop(data_dir: Path, profile: EmbeddingProfile) -> bool:
    pid = running_pid(data_dir, profile)
    if pid is None:
        return False
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except OSError:
            break
    _pid_file(data_dir, profile).unlink(missing_ok=True)
    return True


def _listening_pids(port: int) -> list[int]:
    out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout
    return [int(p) for p in out.split()]


def _wait_gone(pid: int, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except OSError:
            return


def restart(data_dir: Path, profile: EmbeddingProfile) -> int:
    """Stop the profile's llama-server (also one started from another data dir that
    holds its port) and start a fresh one. Clears any bad state the server is in."""
    stop(data_dir, profile)
    for pid in _listening_pids(profile.port):
        os.kill(pid, signal.SIGTERM)
        _wait_gone(pid)
    return start(data_dir, profile)


def tokenize_count(profile: EmbeddingProfile, text: str) -> int:
    """Exact token count with the model's own tokenizer (llama-server /tokenize)."""
    response = httpx.post(f"http://127.0.0.1:{profile.port}/tokenize", json={"content": text}, timeout=30)
    response.raise_for_status()
    return len(response.json()["tokens"])
