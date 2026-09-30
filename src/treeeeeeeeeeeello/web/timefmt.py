"""One way to show timestamps: relative ("3d 4h ago" / "in 2h"), exact on hover."""

from __future__ import annotations

from datetime import UTC, datetime

from markupsafe import Markup, escape

from ..timespan import breakdown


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
    # Minute precision: a live-refreshed "(3m 12s ago)" would be stale in 30 s.
    span = breakdown(max(60, seconds // 60 * 60))
    return f"in {span}" if future else f"{span} ago"


def duration(seconds: float | None, empty: str = "") -> str:
    """Jinja filter: an elapsed time or uptime in seconds → "1h 4m" / "4.2s"."""
    return empty if seconds is None else breakdown(seconds)


FORMATS = {
    "seconds": "%Y-%m-%d %H:%M:%S UTC",
    "minutes": "%Y-%m-%d %H:%M UTC",
    "date": "%Y-%m-%d",
}


def exact(
    value: str | None, precision: str = "seconds", empty: str = "never"
) -> Markup:
    """Jinja filter `ts_exact`: just the exact stored timestamp (UTC), full ISO on hover."""
    when = parse(value)
    if when is None:
        return Markup(escape(empty if not value else value))
    iso = escape(when.isoformat())
    shown = when.astimezone(UTC).strftime(FORMATS[precision])
    return Markup(f'<time class="ts" datetime="{iso}" title="{iso}">{shown}</time>')


def age(value: str | None, bare: bool = True) -> Markup:
    """Jinja filter `age`: just the live age ("1y 7mo"), for layouts that put
    it in its own column; `bare=False` wraps it in parentheses like `ts`.
    static/app.js refreshes every `.ago[data-ts]`, keeping the parentheses choice."""
    when = parse(value)
    if when is None:
        return Markup("")
    # Bare ages sit in their own column, where " ago" is implied: "13y 5mo".
    text = relative(when).removesuffix(" ago") if bare else f"({relative(when)})"
    return Markup(
        f'<span class="ago" data-ts="{escape(when.isoformat())}"'
        f"{' data-bare' if bare else ''}>{escape(text)}</span>"
    )


def ago(value: str | None, precision: str = "seconds", empty: str = "never") -> Markup:
    """Jinja filter `ts`: the exact stored timestamp (ground truth, UTC), followed by
    its age in parentheses, recomputed live in the browser."""
    if parse(value) is None:
        return exact(value, precision, empty)
    return Markup(f"{exact(value, precision)} {age(value, bare=False)}")
