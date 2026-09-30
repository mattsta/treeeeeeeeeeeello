"""One way to show timestamps: relative ("3d ago" / "in 2h"), exact on hover."""

from __future__ import annotations

from datetime import UTC, datetime

from markupsafe import Markup, escape

UNITS = (
    (365 * 86400, "y"),
    (30 * 86400, "mo"),
    (7 * 86400, "w"),
    (86400, "d"),
    (3600, "h"),
    (60, "m"),
)


def parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def relative(when: datetime, now: datetime | None = None) -> str:
    seconds = ((now or datetime.now(UTC)) - when).total_seconds()
    future, seconds = seconds < 0, abs(seconds)
    if seconds < 45:
        return "just now"
    for size, unit in UNITS:
        if seconds >= size:
            amount = int(seconds // size)
            return f"in {amount}{unit}" if future else f"{amount}{unit} ago"
    return "in 1m" if future else "1m ago"


FORMATS = {
    "seconds": "%Y-%m-%d %H:%M:%S UTC",
    "minutes": "%Y-%m-%d %H:%M UTC",
    "date": "%Y-%m-%d",
}


def ago(value: str | None, precision: str = "seconds", empty: str = "never") -> Markup:
    """Jinja filter: the exact stored timestamp (ground truth, UTC), followed by
    its age in parentheses. The age is recomputed live in the browser
    (static/app.js refreshes every `.ago[data-ts]`)."""
    when = parse(value)
    if when is None:
        return Markup(escape(empty if not value else value))
    iso = escape(when.isoformat())
    exact = when.astimezone(UTC).strftime(FORMATS[precision])
    return Markup(
        f'<time class="ts" datetime="{iso}" title="{iso}">{exact}</time>'
        f' <span class="ago" data-ts="{iso}">({escape(relative(when))})</span>'
    )
