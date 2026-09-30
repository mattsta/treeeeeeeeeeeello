"""What the server is doing, in numbers: per-route request latency and errors,
recent errors, and a Prometheus text exposition of everything on /ops.

Routes are keyed by their template ("/c/{card_id}"), not the raw path, so the
table has one row per kind of request. Latency percentiles are over a rolling
window of the last WINDOW requests per route. Thread-safe (route threads and
the event loop both record).
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

WINDOW = 2000  # latency samples kept per route
ERRORS_KEPT = 50


@dataclass
class RouteStats:
    count: int = 0
    client_errors: int = 0
    server_errors: int = 0
    total_ms: float = 0.0
    samples: deque = field(
        default_factory=lambda: deque(maxlen=WINDOW)
    )  # (monotonic, ms)

    def view(self, now: float) -> dict[str, Any]:
        ms = sorted(m for _, m in self.samples)
        recent = sum(1 for t, _ in self.samples if now - t <= 60)

        def at(q: float) -> float | None:
            return round(ms[min(len(ms) - 1, int(q * len(ms)))], 1) if ms else None

        return {
            "count": self.count,
            "per_min": recent,
            "4xx": self.client_errors,
            "5xx": self.server_errors,
            "p50": at(0.5),
            "p95": at(0.95),
            "p99": at(0.99),
            "max": round(ms[-1], 1) if ms else None,
            "mean": round(self.total_ms / self.count, 1) if self.count else None,
        }


class Metrics:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.routes: dict[str, RouteStats] = {}
        self.errors: deque[dict[str, Any]] = deque(maxlen=ERRORS_KEPT)
        self.started = time.time()
        self.in_flight = 0

    def begin(self) -> None:
        with self.lock:
            self.in_flight += 1

    def record(self, method: str, route: str, status: int, ms: float) -> None:
        key = f"{method} {route}"
        with self.lock:
            self.in_flight -= 1
            stats = self.routes.setdefault(key, RouteStats())
            stats.count += 1
            stats.total_ms += ms
            stats.samples.append((time.monotonic(), ms))
            if 400 <= status < 500:
                stats.client_errors += 1
            elif status >= 500:
                stats.server_errors += 1

    def error(self, error_id: str, method: str, path: str, message: str) -> None:
        with self.lock:
            self.errors.appendleft(
                {
                    "id": error_id,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "request": f"{method} {path}",
                    "message": message[:300],
                }
            )

    def view(self) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            routes = [{"route": k, **v.view(now)} for k, v in self.routes.items()]
            errors = list(self.errors)
            in_flight = self.in_flight
        routes.sort(key=lambda r: -(r["p95"] or 0) * max(r["per_min"], 1))
        return {
            "uptime_s": int(time.time() - self.started),
            "in_flight": in_flight,
            "routes": routes,
            "errors": errors,
        }


def prometheus(
    metrics: dict[str, Any],
    hub: dict[str, Any],
    db: dict[str, Any],
    jobs: dict[str, Any],
) -> str:
    """The /ops numbers in Prometheus text exposition format."""
    out: list[str] = []

    def metric(
        name: str,
        kind: str,
        help_text: str,
        samples: list[tuple[dict[str, str], float | int | None]],
    ) -> None:
        out.append(f"# HELP treeeeeeeeeeeello_{name} {help_text}")
        out.append(f"# TYPE treeeeeeeeeeeello_{name} {kind}")
        for labels, value in samples:
            if value is None:
                continue
            label = ",".join(f'{k}="{v}"' for k, v in labels.items())
            out.append(
                f"treeeeeeeeeeeello_{name}{{{label}}} {value}"
                if label
                else f"treeeeeeeeeeeello_{name} {value}"
            )

    routes = metrics["routes"]
    metric(
        "requests_total",
        "counter",
        "Requests handled, by route.",
        [({"route": r["route"]}, r["count"]) for r in routes],
    )
    metric(
        "request_errors_total",
        "counter",
        "Responses with status >= 500, by route.",
        [({"route": r["route"]}, r["5xx"]) for r in routes],
    )
    for q in ("p50", "p95", "p99"):
        metric(
            f"request_ms_{q}",
            "gauge",
            f"Request latency {q} over the recent window, by route (ms).",
            [({"route": r["route"]}, r[q]) for r in routes],
        )
    metric(
        "requests_in_flight",
        "gauge",
        "Requests being handled now.",
        [({}, metrics["in_flight"])],
    )
    metric(
        "uptime_seconds",
        "gauge",
        "Seconds since the server started.",
        [({}, metrics["uptime_s"])],
    )
    for key, value in hub.items():
        if isinstance(value, (int, float)):
            metric(
                f"live_{key}",
                "gauge",
                f"Live hub: {key.replace('_', ' ')}.",
                [({}, value)],
            )
    for key, value in db.items():
        if isinstance(value, (int, float)):
            metric(
                f"db_{key}", "gauge", f"Store: {key.replace('_', ' ')}.", [({}, value)]
            )
    for key, value in jobs.items():
        if isinstance(value, (int, float)):
            metric(
                f"jobs_{key}", "gauge", f"Jobs: {key.replace('_', ' ')}.", [({}, value)]
            )
    return "\n".join(out) + "\n"
