"""Client-side rate limiting driven by Trello's own rate-limit headers.

Trello enforces rolling windows (currently 300 req / 10 s per API key and
100 req / 10 s per token) and reports them on every response:

    x-rate-limit-api-token-interval-ms: 10000
    x-rate-limit-api-token-max:         100
    x-rate-limit-api-token-remaining:   97
    (and the same for api-key, sometimes member)

The limiter does two things:

1. Proactively keeps its own sliding window below a budget (default: 80% of the
   token max), so a normal sync never gets near a 429.
2. Reactively reads the headers after every call. When any bucket's remaining
   count drops to the reserve, it waits for that bucket's interval to roll over.
   Budgets learned from headers replace the defaults.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

HEADER_RE = re.compile(
    r"^x-rate-limit-(?P<bucket>[a-z-]+)-(?P<kind>interval-ms|max|remaining)$"
)


@dataclass
class BucketState:
    interval_ms: int | None = None
    max: int | None = None
    remaining: int | None = None


def parse_rate_limit_headers(headers: Mapping[str, str]) -> dict[str, BucketState]:
    buckets: dict[str, BucketState] = {}
    for name, value in headers.items():
        match = HEADER_RE.match(name.lower())
        if not match:
            continue
        try:
            number = int(value)
        except ValueError:
            continue
        state = buckets.setdefault(match["bucket"], BucketState())
        setattr(state, match["kind"].replace("-", "_"), number)
    return buckets


@dataclass
class RateLimiter:
    max_requests: int = 80
    interval_s: float = 10.0
    """Stop and wait when a server bucket reports this many or fewer remaining."""
    reserve: int = 5
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _sent: deque[float] = field(default_factory=deque)
    buckets: dict[str, BucketState] = field(default_factory=dict)
    total_waited_s: float = 0.0

    def _wait(self, seconds: float) -> None:
        if seconds > 0:
            self.total_waited_s += seconds
            self.sleep(seconds)

    def acquire(self) -> None:
        """Block until one more request fits in the local window."""
        now = self.clock()
        while self._sent and now - self._sent[0] >= self.interval_s:
            self._sent.popleft()
        if len(self._sent) >= self.max_requests:
            self._wait(self.interval_s - (now - self._sent[0]))
            now = self.clock()
            while self._sent and now - self._sent[0] >= self.interval_s:
                self._sent.popleft()
        self._sent.append(now)

    def observe(self, headers: Mapping[str, str]) -> None:
        """Learn from server headers; pause if any bucket is nearly exhausted."""
        parsed = parse_rate_limit_headers(headers)
        if not parsed:
            return
        self.buckets.update(parsed)
        token = parsed.get("api-token")
        if token and token.max:
            self.max_requests = max(1, int(token.max * 0.8))
            if token.interval_ms:
                self.interval_s = token.interval_ms / 1000
        for state in parsed.values():
            if state.remaining is not None and state.remaining <= self.reserve:
                self._wait((state.interval_ms or self.interval_s * 1000) / 1000)
                self._sent.clear()
                return

    def backoff(self, attempt: int, retry_after: str | None) -> None:
        """Wait after a 429 / 5xx. Honors Retry-After, else exponential from 1 s."""
        delay = None
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = None
        if delay is None:
            delay = min(60.0, 2.0**attempt)
        self._wait(delay)
