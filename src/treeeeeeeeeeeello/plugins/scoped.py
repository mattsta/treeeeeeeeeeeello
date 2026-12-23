"""Running one plugin by hand over a scope of cards: what each plugin accepts, reading
its parameters from text, and the run itself (recorded like any other)."""

from __future__ import annotations

import sqlite3
import tomllib
from collections.abc import Callable
from typing import Any

from ..chat import ChatSettings
from ..embedding.profiles import EmbeddingProfile
from . import cards as card_rows
from . import runner
from .base import Plugin, PluginError, check_params

STATUSES = ("open", "archived", "closed-board", "all")


def described() -> list[dict[str, Any]]:
    """Every plugin with its parameters, and which model it needs, if any."""
    return [
        {
            "name": p.name,
            "version": p.version,
            "kind": p.kind,
            "description": p.description,
            "needs": needs(p),
            "params": [
                {
                    "name": key,
                    "type": _type(spec),
                    "required": key in p.params_schema().get("required", []),
                    "default": spec.get("default"),
                    "description": spec.get("description", ""),
                    "example": _as_text(spec.get("default")),
                }
                for key, spec in p.params_schema().get("properties", {}).items()
            ],
        }
        for p in runner.registry().values()
    ]


def needs(plugin: Plugin) -> str | None:
    if getattr(plugin, "uses_chat", False):
        return "chat model"
    return "embedding model" if getattr(plugin, "uses_embeddings", False) else None


def _type(spec: dict[str, Any]) -> str:
    kind = spec.get("type", "string")
    return " or ".join(kind) if isinstance(kind, list) else kind


def _as_text(value: Any) -> str:
    """A default the way `parse_params` reads it back."""
    if value is None:
        return ""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {_as_text(v)}" for k, v in value.items()) + " }"
    if isinstance(value, (list, tuple)):
        return ", ".join(map(str, value))
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


def parse_params(plugin: Plugin, given: dict[str, str]) -> dict[str, Any]:
    """Parameters from form text, by their declared type: text as it is, lists as
    `a, b` (or TOML), anything else as a TOML value. Empty fields use the default."""
    schema = plugin.params_schema().get("properties", {})
    out: dict[str, Any] = {}
    for key, raw in given.items():
        raw = raw.strip()
        if not raw:
            continue
        kind = schema.get(key, {}).get("type", "string")
        if kind == "string":
            out[key] = raw
        elif "array" in kind and not raw.startswith(("[", "{")):
            out[key] = [part.strip() for part in raw.split(",") if part.strip()]
        else:
            try:
                out[key] = tomllib.loads(f"v = {raw}")["v"]
            except tomllib.TOMLDecodeError as exc:
                raise PluginError(
                    f"{plugin.name}: can't read {key} = {raw}: {exc}"
                ) from None
            if kind in ("integer", "number") and (
                isinstance(out[key], bool)
                or not isinstance(out[key], int if kind == "integer" else (int, float))
            ):
                raise PluginError(f"{plugin.name}: {key} must be a number, not {raw}")
    return check_params(plugin, out)


def run(
    conn: sqlite3.Connection,
    name: str,
    params: dict[str, Any],
    boards: list[str] | None,
    status: str,
    embedding: EmbeddingProfile | None,
    chat: ChatSettings | None,
    progress: Callable[..., None] = lambda *_: None,
) -> tuple[int, int]:
    """Run a plugin over the cards of `boards` (refs; None: every board) with `status`.
    Returns (run id, number of cards in scope)."""
    plugin = runner.get(name)
    cards = card_rows.load(conn, boards=boards, status=status)
    progress(f"{name}: {len(cards)} cards in scope")
    run_id, _ = runner.run(
        conn,
        plugin,
        params,
        cards,
        {"boards": boards, "status": status},
        embedding=embedding,
        chat=chat,
        progress=progress,
    )
    return run_id, len(cards)
