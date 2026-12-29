"""Memory awareness for model servers: nothing big starts without asking here first.

`check_start` refuses a start that would not leave the machine a reserve of
free memory, that comes while the system is already under memory pressure, or
(for a large model) while another model server already holds a large model.
The numbers are deliberately pessimistic: the full size of the model files
plus a working allowance counts as needed, and model files other servers have
mapped do not count as reclaimable.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GB = 1_000_000_000
OVERHEAD_BYTES = 2 * GB  # context, compute buffers and the process itself
LARGE_SERVER_BYTES = 4 * GB  # a model server holding more than this is "a big one"
SYSTEM_WIRED_BYTES = 8 * GB  # wired memory macOS itself may account for
RESERVE_SHARE = 0.10  # of all memory, kept free unless a reserve is configured
PRESSURE = {1: "normal", 2: "warning", 4: "critical"}
# Command-line options whose value is a secret (other people's servers have them too).
SECRET_OPTION = re.compile(
    r"(--(?:api[-_]key|hf[-_]token|token|password)|-hft)(=|\s+)\S+"
)


class ResourceError(RuntimeError):
    """Starting this now could exhaust the machine; the message says why."""


@dataclass(frozen=True)
class Memory:
    total: int
    available: int  # free, or reclaimable without swapping or compressing
    pressure: str  # normal | warning | critical | unknown


@dataclass(frozen=True)
class ModelServer:
    pid: int
    rss: int
    command: str


def redact(command: str) -> str:
    """A command line that is safe to show or log: secret option values removed."""
    return SECRET_OPTION.sub(r"\1\2[redacted]", command)


def _run(*command: str) -> str:
    return subprocess.run(command, capture_output=True, check=False, text=True).stdout


def model_servers() -> list[ModelServer]:
    """Every model server running on this machine, whoever started it."""
    found = []
    for line in _run("ps", "-axww", "-o", "pid=,rss=,command=").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and is_model_server(parts[2]):
            found.append(
                ModelServer(int(parts[0]), int(parts[1]) * 1024, redact(parts[2]))
            )
    return found


def is_model_server(command: str) -> bool:
    program = Path(command.split(" ", 1)[0]).name
    return (
        program == "llama-server"
        or "mlx_lm" in command
        or "vllm serve" in command
        or (program == "ollama" and " runner" in command)
    )


def parse_vm_stat(text: str) -> tuple[int, dict[str, int]]:
    """(page size, {counter: pages}) from macOS `vm_stat`."""
    size = re.search(r"page size of (\d+) bytes", text)
    counters = {
        m[1].strip().strip('"'): int(m[2])
        for m in re.finditer(r"^(.+?):\s+(\d+)\.?$", text, re.MULTILINE)
    }
    return int(size[1]) if size else 4096, counters


def darwin_available(vm_stat: str, mapped_by_servers: int) -> int:
    """Memory macOS can hand out without pushing anyone's data to swap: free pages
    plus file cache, less the model files that running servers are using.

    An idle server's model sits in the file cache. While it computes, the GPU driver
    wires those pages, which takes them out of the cache: whatever is wired beyond
    the system's own share is therefore not subtracted a second time."""
    page, n = parse_vm_stat(vm_stat)
    free = n.get("Pages free", 0) + n.get("Pages speculative", 0)
    wired_models = max(0, n.get("Pages wired down", 0) * page - SYSTEM_WIRED_BYTES)
    in_cache = max(0, mapped_by_servers - wired_models)
    cache = max(0, n.get("File-backed pages", 0) * page - in_cache)
    inactive = n.get("Pages inactive", 0) * page
    return free * page + min(cache, inactive)


def pressure() -> str:
    if sys.platform != "darwin":
        return "unknown"
    level = _run("sysctl", "-n", "kern.memorystatus_vm_pressure_level").strip()
    return PRESSURE.get(int(level), "unknown") if level.isdigit() else "unknown"


def memory() -> Memory | None:
    """Current memory, or None where it can't be measured."""
    if sys.platform == "darwin":
        mapped = sum(s.rss for s in model_servers())
        return Memory(
            total=int(_run("sysctl", "-n", "hw.memsize")),
            available=darwin_available(_run("vm_stat"), mapped),
            pressure=pressure(),
        )
    try:
        text = Path("/proc/meminfo").read_text()
    except OSError:
        return None
    kb = {
        m[1]: int(m[2]) for m in re.finditer(r"^(\w+):\s+(\d+) kB", text, re.MULTILINE)
    }
    return Memory(kb["MemTotal"] * 1024, kb["MemAvailable"] * 1024, "unknown")


def gguf_files(gguf: Path) -> list[Path]:
    """All files of a model: every shard of a split GGUF, else the file itself."""
    shard = re.fullmatch(r"(.+)-\d{5}-of-(\d{5})\.gguf", gguf.name)
    if not shard:
        return [gguf]
    return [
        gguf.with_name(f"{shard[1]}-{i:05d}-of-{shard[2]}.gguf")
        for i in range(1, int(shard[2]) + 1)
    ]


def model_need(gguf: Path) -> int:
    """Memory to budget for serving a model: all its files, plus an allowance."""
    return sum(f.stat().st_size for f in gguf_files(gguf)) + OVERHEAD_BYTES


def reserve_bytes(total: int, reserve_gb: float | None) -> int:
    return int(total * RESERVE_SHARE if reserve_gb is None else reserve_gb * GB)


def check_start(
    name: str, need: int, *, reserve_gb: float | None = None, large: bool = False
) -> Memory:
    """Raise ResourceError unless `need` more bytes fit with the reserve to spare.
    `large`: also refuse while another server holds a big model."""
    now = memory()
    if now is None:
        raise ResourceError(
            f"{name}: free memory can't be measured on this system, so it was not started"
        )
    if now.pressure in ("warning", "critical"):
        raise ResourceError(
            f"{name}: not started, the system is under memory pressure ({now.pressure})"
        )
    if large:
        for s in model_servers():
            if s.rss >= LARGE_SERVER_BYTES:
                raise ResourceError(
                    f"{name}: not started, another model server already holds "
                    f"{s.rss / GB:.1f} GB (pid {s.pid}: {s.command[:120]}); "
                    "two big models are never run side by side"
                )
    reserve = reserve_bytes(now.total, reserve_gb)
    if now.available - need < reserve:
        raise ResourceError(
            f"{name}: not started, it needs about {need / GB:.1f} GB and "
            f"{reserve / GB:.1f} GB must stay free, but only {now.available / GB:.1f} GB "
            f"of {now.total / GB:.0f} GB is available"
        )
    return now


def decision(
    name: str, need: int, *, reserve_gb: float | None = None, large: bool = False
) -> dict[str, Any]:
    """What `check_start` would answer right now, as data: {allowed, reason}."""
    try:
        now = check_start(name, need, reserve_gb=reserve_gb, large=large)
    except ResourceError as exc:
        return {"allowed": False, "reason": str(exc)}
    return {
        "allowed": True,
        "reason": f"{name}: it needs about {need / GB:.1f} GB; {now.available / GB:.1f} GB is "
        f"available and {reserve_bytes(now.total, reserve_gb) / GB:.1f} GB must stay free",
    }


def overview() -> dict[str, Any]:
    """Memory and model servers as the guard sees them, for `doctor`, the CLI and
    the web. The memory numbers are None where memory can't be measured."""
    now = memory()
    servers = [
        {
            "pid": s.pid,
            "gb": round(s.rss / GB, 1),
            "big": s.rss >= LARGE_SERVER_BYTES,
            "command": s.command,
        }
        for s in model_servers()
    ]
    return {
        "total_gb": round(now.total / GB, 1) if now else None,
        "available_gb": round(now.available / GB, 1) if now else None,
        "pressure": now.pressure if now else "unknown",
        "tight": bool(now and now.pressure in ("warning", "critical")),
        "model_servers": servers,
    }
