"""Durations for people: "7y 5mo 2d", "3h 12m", "4.2s" — one set of units everywhere.

Calendar units are approximate (a year is 365 days, a month 30), which is plenty
for "how long ago / how long running". The browser mirrors `breakdown` in
static/app.js (`window.span`) so live-refreshed ages read the same.
"""

from __future__ import annotations

UNITS = (
    ("y", 365 * 86400),
    ("mo", 30 * 86400),
    ("d", 86400),
    ("h", 3600),
    ("m", 60),
    ("s", 1),
)


def breakdown(seconds: float, parts: int = 2) -> str:
    """The `parts` largest units starting at the biggest non-zero one, zero units
    dropped: 2707 days → "7y 5mo" (parts=2) / "7y 5mo 2d" (parts=3)."""
    seconds = abs(seconds)
    if seconds < 10:
        return f"{seconds:.1f}s".replace(".0s", "s")
    rest = int(seconds)
    lead = next(i for i, (_, size) in enumerate(UNITS) if rest >= size)
    out = []
    for unit, size in UNITS[lead : lead + parts]:
        amount, rest = divmod(rest, size)
        if amount:
            out.append(f"{amount}{unit}")
    return " ".join(out)


def days(seconds: float) -> str:
    """A day count with its calendar breakdown once that says more:
    "12d", "2707d (7y 5mo 2d)"."""
    count = int(abs(seconds) // 86400)
    if count < 30:
        return f"{count}d"
    return f"{count}d ({breakdown(count * 86400, parts=3)})"
