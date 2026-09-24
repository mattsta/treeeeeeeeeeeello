"""Plugin interface.

A plugin is a small object with a name, a version, a kind, and a pure-ish
`run(ctx, params)` that turns card rows into per-card results. Plugins never
write: the runner (plugins/runner.py) records runs and results with
provenance. Third-party plugins register under the entry-point group
`treeeeeeeeeeeello.plugins` (value: a Plugin instance or zero-arg factory).

Kinds:
  selector  value 1.0 for each selected card (unselected cards are omitted)
  scorer    value = score for every scored card; higher = more important
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable

Kind = Literal["selector", "scorer"]
Card = dict[str, Any]


@dataclass(frozen=True)
class Result:
    card_id: str
    value: float
    reason: str
    detail: dict[str, Any] | None = None


@dataclass
class PluginContext:
    """What a plugin may see: effective (mirror + local) cards in scope, a
    read-only connection for anything else, and the clock the run is pinned to."""

    conn: sqlite3.Connection
    cards: list[Card]
    as_of: datetime = field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class Plugin(Protocol):
    name: str
    version: str
    kind: Kind
    description: str

    def params_schema(self) -> dict[str, Any]:
        """JSON-schema-like description of accepted params (documentation + validation)."""
        ...

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]: ...


class PluginError(ValueError):
    pass


def check_params(plugin: Plugin, params: dict[str, Any]) -> dict[str, Any]:
    """Reject unknown params and fill defaults, per the plugin's schema."""
    schema = plugin.params_schema()
    props = schema.get("properties", {})
    unknown = set(params) - set(props)
    if unknown:
        raise PluginError(f"{plugin.name}: unknown params {sorted(unknown)}; accepted: {sorted(props)}")
    missing = [k for k in schema.get("required", []) if k not in params]
    if missing:
        raise PluginError(f"{plugin.name}: missing required params {missing}")
    return {**{k: v["default"] for k, v in props.items() if "default" in v}, **params}
