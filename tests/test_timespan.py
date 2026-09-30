"""Durations read the same everywhere: largest units first, zero units dropped."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from treeeeeeeeeeeello import timespan
from treeeeeeeeeeeello.web import timefmt

DAY = 86400


@pytest.mark.parametrize(
    ("seconds", "parts", "expected"),
    [
        (0, 2, "0s"),
        (4.25, 2, "4.2s"),
        (42, 2, "42s"),
        (125, 2, "2m 5s"),
        (3642, 2, "1h"),
        (3700, 2, "1h 1m"),
        (3 * DAY + 4 * 3600 + 59, 2, "3d 4h"),
        (2707 * DAY, 2, "7y 5mo"),
        (2707 * DAY, 3, "7y 5mo 2d"),
        (365 * DAY + 3 * DAY, 3, "1y 3d"),
        (-90, 2, "1m 30s"),
    ],
)
def test_breakdown(seconds: float, parts: int, expected: str) -> None:
    assert timespan.breakdown(seconds, parts) == expected


def test_days_adds_breakdown_once_it_helps() -> None:
    assert timespan.days(12 * DAY) == "12d"
    assert timespan.days(2707 * DAY + 500) == "2707d (7y 5mo 2d)"


def test_relative_is_minute_precise() -> None:
    now = datetime(2026, 9, 30, tzinfo=UTC)
    assert timefmt.relative(now - timedelta(seconds=10), now) == "just now"
    assert timefmt.relative(now - timedelta(seconds=100), now) == "1m ago"
    assert (
        timefmt.relative(now - timedelta(days=3, hours=4, minutes=5), now)
        == "3d 4h ago"
    )
    assert timefmt.relative(now - timedelta(days=2707), now) == "7y 5mo ago"
    assert timefmt.relative(now + timedelta(hours=2), now) == "in 2h"


def test_split_filters_render_the_same_parts_as_ts() -> None:
    stamp = "2019-10-26T00:11:18+00:00"
    exact = str(timefmt.exact(stamp, "date"))
    bare, wrapped = str(timefmt.age(stamp)), str(timefmt.age(stamp, bare=False))
    assert ">2019-10-26</time>" in exact
    assert "data-bare" in bare and " ago" not in bare and "(" not in bare
    assert "data-bare" not in wrapped and " ago)</span>" in wrapped
    assert str(timefmt.ago(stamp, "date")) == f"{exact} {wrapped}"
    assert str(timefmt.age(None)) == "" and str(timefmt.ago(None)) == "never"
