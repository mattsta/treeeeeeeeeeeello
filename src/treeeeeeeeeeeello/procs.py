"""Process registry: every long-running process this project starts is recorded here.

One registry per machine user (not per data dir), so a server started against
data/sandbox is as visible as one started against data/. Each record holds the
pid, process group, command, port, log file, owner and start time. A record is
live only while its pid is alive AND that pid still runs the recorded program,
so a recycled pid never passes for our server. Stale records are pruned on read.

Nothing is launched and abandoned:
- spawn() waits until the process is healthy; if it never is, it is stopped
  again and the error carries the tail of its log.
- A port held by a process that is not in the registry is refused with that
  process's pid and command; it is never killed implicitly (see orphans()).
- Every record has an owner. Whoever starts processes for a bounded purpose
  (the web server, a test session) stops what it owns when it ends.

Location: $TREEEEEEEEEEEELLO_STATE_DIR, else $XDG_STATE_HOME/treeeeeeeeeeeello,
else ~/.local/state/treeeeeeeeeeeello; records live in its procs/ directory.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .config import DB_FILENAME
from .resources import is_model_server, redact

log = logging.getLogger("treeeeeeeeeeeello.procs")

OWNER_ENV = "TREEEEEEEEEEEELLO_PROC_OWNER"


class ProcError(RuntimeError):
    pass


def state_dir() -> Path:
    if explicit := os.environ.get("TREEEEEEEEEEEELLO_STATE_DIR"):
        return Path(explicit)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "treeeeeeeeeeeello"


def registry_dir() -> Path:
    path = state_dir() / "procs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_owner() -> str:
    """Owner for processes started from here: $TREEEEEEEEEEEELLO_PROC_OWNER, else "cli"."""
    return os.environ.get(OWNER_ENV) or "cli"


@dataclass
class Proc:
    name: str  # unique key, e.g. "embed:qwen3-embedding-0.6b", "web:8421"
    kind: str  # "embed", "web", "test", …
    pid: int
    command: list[str]
    match: str  # substring the live process's command line must contain
    pgid: int | None = None  # process group we may signal (None: signal the pid only)
    port: int | None = None
    health_url: str | None = None
    data_dir: str | None = None
    cwd: str | None = None
    log: str | None = None
    owner: str = "cli"
    started: str = field(
        default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    def uptime_s(self) -> float:
        started = datetime.strptime(self.started, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC
        )
        return (datetime.now(UTC) - started).total_seconds()

    def healthy(self) -> bool | None:
        """True/False from the health URL; None when the process has none."""
        if not self.health_url:
            return None
        return _http_ok(self.health_url)

    def log_tail(self, lines: int = 20) -> str:
        return redact(tail(Path(self.log), lines)) if self.log else ""


# --- process inspection ---------------------------------------------------------------


def command_line(pid: int) -> str | None:
    """The live command line of `pid`, or None if there is no such process."""
    out = subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        check=False,
        text=True,
    )
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def alive(pid: int) -> bool:
    """Running (a zombie, exited but not yet reaped, counts as gone; our own
    exited children are reaped here)."""
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass  # not our child
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        check=False,
        text=True,
    )
    return out.returncode == 0 and not out.stdout.strip().startswith("Z")


def listeners(port: int) -> list[int]:
    """Pids listening on a local TCP port."""
    out = subprocess.run(
        ["lsof", "-nP", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
        capture_output=True,
        check=False,
        text=True,
    )
    return sorted({int(p) for p in out.stdout.split()})


def tail(path: Path, lines: int = 20) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max(16_000, 400 * lines)))
            return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-lines:])
    except OSError:
        return ""


def _http_ok(url: str) -> bool:
    try:
        return httpx.get(url, timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def is_live(proc: Proc) -> bool:
    if not alive(proc.pid):
        return False
    cmd = command_line(proc.pid)
    return cmd is not None and proc.match in cmd


# --- registry ------------------------------------------------------------------------


def _abs(path: Path | None) -> str | None:
    return str(path.resolve()) if path else None


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)


def _path(name: str) -> Path:
    return registry_dir() / f"{_slug(name)}.json"


def record(proc: Proc) -> Proc:
    path = _path(proc.name)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(proc), indent=2))
    tmp.replace(path)
    return proc


def forget(name: str) -> None:
    _path(name).unlink(missing_ok=True)


def _load(path: Path) -> Proc | None:
    try:
        return Proc(**json.loads(path.read_text()))
    except (OSError, ValueError, TypeError) as exc:
        log.warning("unreadable process record %s (%s); removed", path.name, exc)
        path.unlink(missing_ok=True)
        return None


def _live(path: Path) -> Proc | None:
    """The record at `path` if its process is live; a dead record is pruned."""
    if not path.exists() or (proc := _load(path)) is None:
        return None
    if not is_live(proc):
        log.info("process %s (pid %d) is gone; record pruned", proc.name, proc.pid)
        path.unlink(missing_ok=True)
        return None
    return proc


def get(name: str) -> Proc | None:
    """The live record for `name`, or None."""
    return _live(_path(name))


def all_procs(owner: str | None = None, kind: str | None = None) -> list[Proc]:
    """Every live registered process (dead records pruned), oldest first."""
    procs = [p for path in registry_dir().glob("*.json") if (p := _live(path))]
    return sorted(
        (
            p
            for p in procs
            if (owner is None or p.owner == owner) and (kind is None or p.kind == kind)
        ),
        key=lambda p: p.started,
    )


# --- lifecycle -----------------------------------------------------------------------


def _port_holder(port: int) -> str:
    return "; ".join(
        f"pid {pid}: {redact(command_line(pid) or '?')}" for pid in listeners(port)
    )


def spawn(
    name: str,
    kind: str,
    command: list[str],
    *,
    log_path: Path,
    port: int | None = None,
    health_url: str | None = None,
    match: str | None = None,
    data_dir: Path | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    owner: str | None = None,
    wait_s: float = 120,
    ready: Callable[[], bool] | None = None,
) -> Proc:
    """Start `command` in its own process group, record it, and wait until it is healthy.

    Idempotent: a live, healthy process already registered under `name` is returned
    as is. A port held by anything else is refused (never killed). A process that
    exits or never becomes healthy is stopped and reported with its log tail."""
    if (existing := get(name)) is not None:
        if existing.healthy() is not False:
            return existing
        log.warning(
            "%s (pid %d) is registered but unhealthy; restarting it", name, existing.pid
        )
        stop(name)
    if port is not None and listeners(port):
        raise ProcError(
            f"{name}: port {port} is already in use by a process this project did not start "
            f"({_port_holder(port)}). Stop it, or see `treeeeeeeeeeeello procs list`."
        )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as out:
        out.write(
            f"\n# started {time.strftime('%Y-%m-%d %H:%M:%S')} as {name}: {redact(' '.join(command))}\n"
        )
        out.flush()
        process = subprocess.Popen(
            command,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
    proc = record(
        Proc(
            name=name,
            kind=kind,
            pid=process.pid,
            pgid=process.pid,
            command=command,
            match=match or Path(command[0]).name,
            port=port,
            health_url=health_url,
            data_dir=_abs(data_dir),
            cwd=_abs(cwd or Path.cwd()),
            log=_abs(log_path),
            owner=owner or default_owner(),
        )
    )
    log.info(
        "started %s: pid %d%s (owner %s)",
        name,
        process.pid,
        f", port {port}" if port else "",
        proc.owner,
    )
    check = ready or (lambda: proc.healthy() is not False)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            forget(name)
            raise ProcError(
                f"{name}: exited with status {process.returncode} while starting; "
                f"log {log_path}:\n{tail(log_path)}"
            )
        if check():
            return proc
        time.sleep(0.25)
    stop(name)
    raise ProcError(
        f"{name}: not healthy after {wait_s:.0f}s, so it was stopped again; "
        f"log {log_path}:\n{tail(log_path)}"
    )


def register_self(
    name: str,
    kind: str,
    *,
    port: int | None = None,
    health_url: str | None = None,
    data_dir: Path | None = None,
    log_path: Path | None = None,
    owner: str | None = None,
) -> Proc:
    """Record the current process (a foreground server). Only its pid is ever
    signalled: its process group is the user's shell job."""
    import sys

    return record(
        Proc(
            name=name,
            kind=kind,
            pid=os.getpid(),
            pgid=None,
            command=list(sys.argv),
            match=Path(sys.argv[0]).name,
            port=port,
            health_url=health_url,
            data_dir=_abs(data_dir),
            cwd=str(Path.cwd()),
            log=_abs(log_path),
            owner=owner or default_owner(),
        )
    )


def adopt(
    name: str,
    kind: str,
    pid: int,
    *,
    port: int | None = None,
    health_url: str | None = None,
    match: str,
    data_dir: Path | None = None,
    log_path: Path | None = None,
    owner: str = "adopted",
) -> Proc:
    """Record an already-running process of ours that has no record (e.g. started
    before the registry existed), so it is visible and stoppable again."""
    cmd = command_line(pid) or ""
    if match not in cmd:
        raise ProcError(
            f"pid {pid} does not look like {name} ({cmd or 'no such process'})"
        )
    return record(
        Proc(
            name=name,
            kind=kind,
            pid=pid,
            pgid=None,
            command=cmd.split(),
            match=match,
            port=port,
            health_url=health_url,
            data_dir=_abs(data_dir),
            log=_abs(log_path),
            owner=owner,
        )
    )


def _signal(proc: Proc, sig: int) -> None:
    try:
        if proc.pgid is not None:
            os.killpg(proc.pgid, sig)
        else:
            os.kill(proc.pid, sig)
    except ProcessLookupError, PermissionError:
        pass  # already gone (macOS answers EPERM for a group left with only zombies)


def stop(name: str, timeout_s: float = 10) -> bool:
    """SIGTERM the process (its whole group when we started it), SIGKILL after
    `timeout_s`, then drop the record. False when nothing live was registered."""
    proc = get(name)
    if proc is None:
        forget(name)
        return False
    if proc.pid == os.getpid():
        forget(name)  # a server stopping itself only drops its record
        return True
    _signal(proc, signal.SIGTERM)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and alive(proc.pid):
        time.sleep(0.1)
    if alive(proc.pid):
        log.warning(
            "%s (pid %d) ignored SIGTERM for %.0fs; killing it",
            name,
            proc.pid,
            timeout_s,
        )
        _signal(proc, signal.SIGKILL)
        for _ in range(50):
            if not alive(proc.pid):
                break
            time.sleep(0.1)
    forget(name)
    log.info("stopped %s (pid %d)", name, proc.pid)
    return True


def stop_many(procs: Iterable[Proc]) -> list[str]:
    return [p.name for p in procs if stop(p.name)]


def orphans(ports: Iterable[int]) -> list[tuple[int, int, str]]:
    """(port, pid, command) for listeners on our ports that are not registered but
    are ours. Reported, never killed implicitly."""
    registered = {p.pid for p in all_procs()}
    by_port = all_listeners()
    found = []
    for port in sorted(set(ports)):
        for pid in sorted(by_port.get(port, ())):
            cmd = command_line(pid) or ""
            if pid not in registered and is_ours(pid, cmd):
                found.append((port, pid, redact(cmd)))
    return found


def all_listeners() -> dict[int, set[int]]:
    """{port: pids} for every local TCP listener, from one lsof call."""
    out = subprocess.run(
        ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"],
        capture_output=True,
        check=False,
        text=True,
    ).stdout
    found: dict[int, set[int]] = {}
    pid = None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None and ":" in line:
            port = line.rsplit(":", 1)[1]
            if port.isdigit():
                found.setdefault(int(port), set()).add(pid)
    return found


def writes_our_log(pid: int) -> bool:
    """Its output goes to <data dir>/logs/*.log of one of our data dirs (one that
    holds a store). Whatever we start does that; nobody else's process does."""
    out = subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), "-d", "1,2", "-Fn"],
        capture_output=True,
        check=False,
        text=True,
    ).stdout
    files = (Path(line[1:]) for line in out.splitlines() if line.startswith("n/"))
    return any(
        f.suffix == ".log"
        and f.parent.name == "logs"
        and (f.parent.parent / DB_FILENAME).exists()
        for f in files
    )


def is_ours(pid: int, cmd: str) -> bool:
    """Did this project start this process? A model server's command line proves
    nothing: another project may serve the same model file, with the same options,
    even from our data dir. So a model server is ours only if it writes our log."""
    if is_model_server(cmd) or ".gguf" in cmd:
        return writes_our_log(pid)
    return "treeeeeeeeeeeello" in cmd or writes_our_log(pid)


def choose(
    names: Iterable[str] = (),
    *,
    everything: bool = False,
    owner: str | None = None,
    gone: bool = False,
) -> list[Proc]:
    """The live processes a stop request means: by name, all of them, everything one
    owner started, or everything whose owner has exited."""
    live = all_procs()
    live_names, wanted = {p.name for p in live}, set(names)
    return [
        p
        for p in live
        if everything
        or p.name in wanted
        or (owner and p.owner == owner)
        or (gone and owner_gone(p, live_names))
    ]


def stop_orphans(ports: Iterable[int]) -> list[tuple[int, int, str]]:
    """Stop every orphan on `ports` (see orphans()); returns what was stopped."""
    found = orphans(ports)
    for _port, pid, _cmd in found:
        kill_pid(pid)
    return found


def owner_gone(proc: Proc, live_names: set[str]) -> bool:
    """Owned by a process (e.g. web:8421) that has exited without stopping it."""
    return ":" in proc.owner and proc.owner not in live_names


def summary(ports: Iterable[int] = ()) -> tuple[list[dict], list[dict]]:
    """(registered, orphans) as display rows. Orphans: unregistered listeners of
    ours on `ports` (plus every registered port)."""
    live = all_procs()
    names = {p.name for p in live}
    rows = [
        {
            "name": p.name,
            "kind": p.kind,
            "pid": p.pid,
            "port": p.port,
            "owner": p.owner,
            "owner_gone": owner_gone(p, names),
            "healthy": p.healthy(),
            "uptime_s": int(p.uptime_s()),
            "started": p.started,
            "data_dir": p.data_dir,
            "log": p.log,
        }
        for p in live
    ]
    scan = set(ports) | {p.port for p in live if p.port}
    strays = [
        {"port": port, "pid": pid, "command": cmd} for port, pid, cmd in orphans(scan)
    ]
    return rows, strays


def kill_pid(pid: int, timeout_s: float = 10) -> None:
    """Stop one unregistered process (an orphan the user chose to stop)."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and alive(pid):
        time.sleep(0.1)
    if alive(pid):
        os.kill(pid, signal.SIGKILL)
