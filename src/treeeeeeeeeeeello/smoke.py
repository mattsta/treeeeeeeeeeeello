"""Smoke crawl: open every kind of page a running server has and report anything broken.

Starts from the top-level pages, follows internal links and htmx GET fragments
(`hx-get`) breadth-first, and keeps a few examples of each URL pattern (ids are
normalised) so every kind of page is covered without visiting all 2,400 cards.
A page fails on an HTTP error, a server error fragment, or a template error.
Model-backed endpoints (they queue embedding jobs) are skipped unless asked for.
"""

from __future__ import annotations

import re
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

START = [
    "/",
    "/sources",
    "/report",
    "/report?grain=year",
    "/explore",
    "/eval",
    "/jobs",
    "/audit",
    "/models",
    "/runs",
    "/plugins",
    "/synthetic",
    "/search?q=a",
    "/synthetic/new",
    "/ops",
    "/procs",
    "/live/status.json",
    "/healthz",
]
SKIP = re.compile(
    r"^/(static|assets)/|/raw$|/run$|^/procs/.+/logs$|\.csv$|^/api/|/cancel$|/debug/"
)
MODEL = re.compile(
    r"/similar$|^/search/semantic|^/explore/(data|compare)\.json|^/explore/sweeps"
)
BROKEN = (
    "Something failed on the server",
    "TemplateSyntaxError",
    "UndefinedError",
    "Traceback (most recent",
)
# Trello ids (24 hex), numbers, local card ids, and shortLinks (8 characters mixing
# letters with digits or capitals, so words like "progress" stay words).
ID = re.compile(
    r"^(?:[0-9a-f]{24}|[0-9]+|local-[0-9a-f]+|(?=[A-Za-z0-9]*[A-Z0-9])(?=[A-Za-z0-9]*[a-z])[A-Za-z0-9]{8})$"
)


def pattern(path: str) -> str:
    """/b/5cb1f3…/columns → /b/:id/columns (a page kind, whatever the ids)."""
    parts = urlsplit(path)
    segments = ["/".join(":id" if ID.match(s) else s for s in parts.path.split("/"))]
    return segments[0] + (
        "?" + "&".join(sorted(k.split("=")[0] for k in parts.query.split("&")))
        if parts.query
        else ""
    )


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        for key in ("href", "hx-get"):
            if (value := a.get(key)) and not value.startswith(
                ("#", "javascript:", "mailto:")
            ):
                self.found.append(value)


@dataclass
class Result:
    checked: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)

    def summary(self) -> dict[str, Any]:
        slowest = sorted(self.checked, key=lambda c: -c["ms"])[:10]
        return {
            "pages": len(self.checked),
            "patterns": len({c["pattern"] for c in self.checked}),
            "failures": self.failures,
            "slowest": slowest,
            "skipped": dict(self.skipped),
        }


def crawl(
    base: str,
    max_pages: int = 250,
    per_pattern: int = 3,
    models: bool = False,
    timeout: float = 60,
) -> Result:
    base = base.rstrip("/")
    result = Result()
    seen_urls: set[str] = set()
    per: Counter = Counter()
    queue: deque[tuple[str, str]] = deque((u, "start") for u in START)
    with httpx.Client(
        timeout=timeout, follow_redirects=True, headers={"HX-Request": "false"}
    ) as http:
        while queue and len(result.checked) < max_pages:
            path, found_on = queue.popleft()
            if path in seen_urls:
                continue
            seen_urls.add(path)
            kind = pattern(path)
            if SKIP.search(urlsplit(path).path):
                result.skipped["files, downloads, actions"] += 1
                continue
            if MODEL.search(urlsplit(path).path) and not models:
                result.skipped["model-backed (use --models)"] += 1
                continue
            if per[kind] >= per_pattern:
                continue
            per[kind] += 1
            start = time.monotonic()
            content_type = ""
            try:
                response = http.get(base + path)
                status, body, content_type = (
                    response.status_code,
                    response.text,
                    response.headers.get("content-type", ""),
                )
            except httpx.HTTPError as exc:
                status, body = 0, f"{type(exc).__name__}: {exc}"
            ms = round((time.monotonic() - start) * 1000, 1)
            result.checked.append(
                {"url": path, "pattern": kind, "status": status, "ms": ms}
            )
            problem = (
                f"HTTP {status}"
                if status == 0 or status >= 400
                else next(
                    (f"page shows {marker!r}" for marker in BROKEN if marker in body),
                    None,
                )
            )
            if problem:
                excerpt = re.sub(r"<[^>]+>", " ", body)
                excerpt = re.sub(r"\s+", " ", excerpt).strip()[:300]
                result.failures.append(
                    {
                        "url": path,
                        "found_on": found_on,
                        "problem": problem,
                        "excerpt": excerpt,
                    }
                )
                continue
            if "html" not in content_type:
                continue
            parser = Links()
            parser.feed(body)
            for link in sorted(set(parser.found)):
                target = urljoin(base + path, link)
                if not target.startswith(base):
                    continue
                parts = urlsplit(target)
                local = parts.path + (f"?{parts.query}" if parts.query else "")
                if local not in seen_urls:
                    queue.append((local, path))
    return result
