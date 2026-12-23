"""Load test: N simulated people on one board, over the live socket and HTTP.

Each simulated person:
- loads the board page, then opens the live socket (hello → welcome),
- moves a cursor at `cursor_hz` while active (a share `active` of the time),
- opens a card panel every ~`view_every` seconds (HTTP + a `view` message),
- optionally moves a card every ~`write_every` seconds (HTTP POST),
- pings every 15 s, and counts every message it receives.

Measured: HTTP latency per kind (p50/p95/p99/max), socket connect time,
op delivery latency (POST start → the op arriving at every other person),
messages and bytes received per person per second, resyncs, errors, and the
server's CPU and memory (sampled from its pid).

Writes change the store: run them against a copy (`--data-dir data/repro`).
"""

from __future__ import annotations

import asyncio
import json
import random
import resource
import sqlite3
import statistics
import subprocess
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import connect as ws_connect

from . import procs
from .config import AppConfig


@dataclass
class Plan:
    url: str
    board: str
    cards: list[str]
    lists: list[str]
    users: int = 50
    seconds: float = 30.0
    cursor_hz: float = 10.0
    active: float = 0.5
    view_every: float = 20.0
    write_every: float = 0.0  # 0: no writes
    ramp: float = 5.0  # seconds over which people arrive
    server_pid: int | None = None


@dataclass
class Stats:
    http: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    http_errors: Counter = field(default_factory=Counter)
    ws_connect: list[float] = field(default_factory=list)
    ws_errors: Counter = field(default_factory=Counter)
    received: Counter = field(default_factory=Counter)
    bytes: int = 0
    op_latency: list[float] = field(default_factory=list)
    sent: Counter = field(default_factory=Counter)
    cpu: list[float] = field(default_factory=list)
    rss_mb: list[float] = field(default_factory=list)
    pending_ops: dict[str, float] = field(
        default_factory=dict
    )  # card → POST start (monotonic)


def writes_live_store(config: AppConfig, live: AppConfig, url: str | None) -> bool:
    """Would the run write to the store the config names (`live`)? `config` is the
    store chosen for this run; with a `url`, the store of the server there counts,
    when the process registry knows that server."""
    data_dir = config.data_dir
    if url is not None:
        port = httpx.URL(url).port
        served = [p for p in procs.all_procs(kind="web") if p.port == port]
        if not served or not served[0].data_dir:
            return False
        data_dir = Path(served[0].data_dir)
    try:
        return data_dir.samefile(live.data_dir)
    except FileNotFoundError:
        return data_dir.resolve() == live.data_dir.resolve()


def target(
    conn: sqlite3.Connection, board_ids: list[str] | None = None
) -> tuple[str, list[str], list[str]]:
    """(board, its open cards, its open lists): the given board, or the one with
    the most open cards. A board without cards is still a page to load."""
    if board_ids is None:
        board_ids = [
            r[0]
            for r in conn.execute(
                "SELECT b.id FROM boards b LEFT JOIN cards c"
                " ON c.board_id = b.id AND c.closed = 0 AND c.deleted = 0"
                " WHERE b.deleted = 0 GROUP BY b.id ORDER BY count(c.id) DESC LIMIT 1"
            )
        ]
    if not board_ids:
        raise LookupError("no boards in this store: sync or import some first")
    board = board_ids[0]
    cards = conn.execute(
        "SELECT id FROM eff_cards WHERE board_id = ? AND is_open = 1", (board,)
    )
    lists = conn.execute(
        "SELECT id FROM lists WHERE board_id = ? AND closed = 0", (board,)
    )
    return board, [r[0] for r in cards], [r[0] for r in lists]


def raise_file_limit(want: int = 16384) -> None:
    """Many sockets in one process: lift the soft open-files limit (up to the hard one)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = want if hard == resource.RLIM_INFINITY else min(want, hard)
    if soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))


def percentiles(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))] * 1000, 1)

    return {
        "n": len(values),
        "p50": at(0.50),
        "p95": at(0.95),
        "p99": at(0.99),
        "max": round(ordered[-1] * 1000, 1),
    }


async def _timed(stats: Stats, kind: str, request) -> httpx.Response | None:
    start = time.monotonic()
    try:
        response = await request
    except httpx.HTTPError as exc:
        stats.http_errors[f"{kind}: {type(exc).__name__}"] += 1
        return None
    stats.http[kind].append(time.monotonic() - start)
    if response.status_code >= 400:
        stats.http_errors[f"{kind}: {response.status_code}"] += 1
    return response


async def person(
    i: int, plan: Plan, stats: Stats, http: httpx.AsyncClient, stop: float
) -> None:
    await asyncio.sleep(plan.ramp * i / max(plan.users, 1))
    client = f"load-{i}"
    headers = {"X-Live-Client": client, "X-Live-Name": f"load {i}"}
    await _timed(stats, "board page", http.get(f"{plan.url}/b/{plan.board}"))
    ws_url = plan.url.replace("http", "ws", 1) + "/live"
    start = time.monotonic()
    try:
        ws = await ws_connect(ws_url, open_timeout=30, max_queue=None)
    except Exception as exc:  # noqa: BLE001 - counted, the run goes on
        stats.ws_errors[f"connect: {type(exc).__name__}"] += 1
        return
    await ws.send(
        json.dumps(
            {
                "type": "hello",
                "client": client,
                "user": client,
                "name": f"load {i}",
                "rooms": [f"board:{plan.board}"],
            }
        )
    )

    async def receive() -> None:
        try:
            async for raw in ws:
                now = time.monotonic()
                stats.bytes += len(raw)
                m = json.loads(raw)
                kind = m.get("type")
                stats.received[kind] += 1
                if kind == "welcome":
                    stats.ws_connect.append(now - start)
                elif kind == "op" and (m.get("by") or {}).get("client") != client:
                    sent = stats.pending_ops.get(m.get("card"))
                    if sent is not None:
                        stats.op_latency.append(now - sent)
        except Exception as exc:  # noqa: BLE001
            if time.monotonic() < stop:
                stats.ws_errors[f"receive: {type(exc).__name__}"] += 1

    receiver = asyncio.create_task(receive())
    rng = random.Random(i)
    x, y = rng.random(), rng.random()
    next_view = time.monotonic() + rng.uniform(1, plan.view_every)
    next_write = (
        time.monotonic() + rng.uniform(1, plan.write_every)
        if plan.write_every
        else float("inf")
    )
    next_ping = time.monotonic() + 15
    active = rng.random() < plan.active
    try:
        while (now := time.monotonic()) < stop:
            if active and plan.cursor_hz:
                x = min(1.0, max(0.0, x + rng.uniform(-0.01, 0.01)))
                y = min(1.0, max(0.0, y + rng.uniform(-0.01, 0.01)))
                await ws.send(
                    json.dumps(
                        {
                            "type": "cursor",
                            "room": f"board:{plan.board}",
                            "x": round(x, 4),
                            "y": round(y, 4),
                        }
                    )
                )
                stats.sent["cursor"] += 1
            if now >= next_view and plan.cards:
                card = rng.choice(plan.cards)
                await ws.send(json.dumps({"type": "view", "card": card}))
                await _timed(
                    stats,
                    "card panel",
                    http.get(f"{plan.url}/c/{card}", headers=headers),
                )
                next_view = now + rng.uniform(0.5, 1.5) * plan.view_every
            if now >= next_write and plan.cards and plan.lists:
                card = rng.choice(plan.cards)
                stats.pending_ops[card] = time.monotonic()
                await _timed(
                    stats,
                    "move (write)",
                    http.post(
                        f"{plan.url}/c/{card}/move",
                        headers=headers,
                        data={
                            "list_id": rng.choice(plan.lists),
                            "prev_id": "",
                            "next_id": "",
                        },
                    ),
                )
                next_write = now + rng.uniform(0.5, 1.5) * plan.write_every
            if now >= next_ping:
                await ws.send('{"type":"ping"}')
                next_ping = now + 15
            if active and rng.random() < 0.02:
                active = False  # people stop moving the mouse…
            elif not active and rng.random() < 0.01:
                active = True  # …and start again
            await asyncio.sleep(1 / plan.cursor_hz if plan.cursor_hz else 0.5)
    finally:
        receiver.cancel()
        await ws.close()


async def sample_server(plan: Plan, stats: Stats, stop: float) -> None:
    if not plan.server_pid:
        return
    while time.monotonic() < stop:
        # In a thread: blocking here would stall every simulated person and be measured.
        out = await asyncio.to_thread(
            subprocess.run,
            ["ps", "-o", "%cpu=,rss=", "-p", str(plan.server_pid)],
            capture_output=True,
            check=False,
            text=True,
        )
        parts = out.stdout.split()
        if len(parts) == 2:
            stats.cpu.append(float(parts[0]))
            stats.rss_mb.append(int(parts[1]) / 1024)
        await asyncio.sleep(1)


async def _run(plan: Plan) -> dict[str, Any]:
    raise_file_limit()
    stats = Stats()
    stop = time.monotonic() + plan.ramp + plan.seconds
    limits = httpx.Limits(
        max_connections=plan.users * 2, max_keepalive_connections=plan.users
    )
    async with httpx.AsyncClient(timeout=60, limits=limits) as http:
        started = time.monotonic()
        await asyncio.gather(
            sample_server(plan, stats, stop),
            *(person(i, plan, stats, http, stop) for i in range(plan.users)),
        )
        elapsed = time.monotonic() - started
    per_person_s = max(plan.users, 1) * max(plan.seconds, 1e-9)
    return {
        "users": plan.users,
        "seconds": plan.seconds,
        "cursor_hz": plan.cursor_hz,
        "active": plan.active,
        "write_every": plan.write_every,
        "elapsed_s": round(elapsed, 1),
        "http_ms": {k: percentiles(v) for k, v in sorted(stats.http.items())},
        "ws_connect_ms": percentiles(stats.ws_connect),
        "op_delivery_ms": percentiles(stats.op_latency),
        "received_per_person_s": round(sum(stats.received.values()) / per_person_s, 1),
        "kb_per_person_s": round(stats.bytes / 1024 / per_person_s, 1),
        "received": dict(stats.received),
        "sent": dict(stats.sent),
        "errors": dict(stats.http_errors + stats.ws_errors),
        "server_cpu_pct": {
            "mean": round(statistics.mean(stats.cpu), 1),
            "max": max(stats.cpu),
        }
        if stats.cpu
        else None,
        "server_rss_mb": round(max(stats.rss_mb), 1) if stats.rss_mb else None,
    }


def run(plan: Plan) -> dict[str, Any]:
    return asyncio.run(_run(plan))
