"""Discover plugins, run them with provenance, and read results back."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.metadata import entry_points
from typing import Any

from ..chat import ChatSession, ChatSettings
from ..embedding.profiles import EmbeddingProfile
from ..store import utcnow
from .base import Plugin, PluginContext, PluginError, Result, check_params
from .builtin import BUILTINS
from .categorize import LlmCategorizer
from .cards import input_snapshot
from .model_plugins import MODEL_PLUGINS
from .vectors import Embedder

ENTRY_POINT_GROUP = "treeeeeeeeeeeello.plugins"


def registry() -> dict[str, Plugin]:
    """Built-ins plus any installed entry-point plugins (which may override)."""
    plugins: dict[str, Plugin] = {
        p.name: p for p in [*BUILTINS, *MODEL_PLUGINS, LlmCategorizer()]
    }
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        obj = ep.load()
        # A class has the attributes of a Plugin too, but only an instance is one.
        ready = isinstance(obj, Plugin) and not isinstance(obj, type)
        plugin = obj if ready or not callable(obj) else obj()
        if not isinstance(plugin, Plugin):
            raise PluginError(f"entry point {ep.name!r} did not provide a Plugin")
        plugins[plugin.name] = plugin
    return plugins


def get(name: str) -> Plugin:
    plugins = registry()
    if name not in plugins:
        raise PluginError(
            f"unknown plugin {name!r}; available: {', '.join(sorted(plugins))}"
        )
    return plugins[name]


def canonical(params: dict[str, Any]) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)


def run(
    conn: sqlite3.Connection,
    plugin: Plugin,
    params: dict[str, Any],
    cards: list[dict[str, Any]],
    scope: dict[str, Any],
    as_of: datetime | None = None,
    build_id: int | None = None,
    embedding: EmbeddingProfile | None = None,
    progress: Callable[..., None] = lambda *_: None,
    chat: ChatSettings | None = None,
) -> tuple[int, list[Result]]:
    """Run one plugin over `cards`; record the run and its results. Returns (run_id, results).

    Embedding plugins (`uses_embeddings = True`) get an Embedder for `embedding`
    bound to this run; the profile (model file, prompts) becomes part of the
    recorded params, so results can be traced to the exact model and prompts.
    Chat plugins (`uses_chat = True`) likewise get a ChatSession for `chat`, closed
    when the run ends (which stops a chat server it started)."""
    params = check_params(plugin, params)
    as_of = as_of or datetime.now(UTC)
    uses_embeddings = getattr(plugin, "uses_embeddings", False)
    uses_chat = getattr(plugin, "uses_chat", False)
    provenance = {**params, "as_of": as_of.isoformat()}
    if uses_chat:
        if chat is None:
            raise PluginError(
                f"{plugin.name} needs a chat model ([models] in workspaces.config.toml)"
            )
        provenance["_chat"] = {
            "model": chat.name,
            "base_url": chat.model.base_url,
        }
    if uses_embeddings:
        if embedding is None:
            raise PluginError(
                f"{plugin.name} needs an embedding profile ([embedding] in workspaces.config.toml)"
            )
        provenance["_embedding"] = {
            "profile": embedding.name,
            "model_file": embedding.gguf.name,
            "pooling": embedding.pooling,
            "prompts": embedding.prompts,
        }
    params_json = canonical(provenance)
    seq, op = input_snapshot(conn)
    cur = conn.execute(
        "INSERT INTO plugin_runs (plugin, version, kind, params, params_hash, input_seq, input_op, scope,"
        " build_id, started_at, status, cards_in) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)",
        (
            plugin.name,
            plugin.version,
            plugin.kind,
            params_json,
            hashlib.sha256(params_json.encode()).hexdigest(),
            seq,
            op,
            canonical(scope),
            build_id,
            utcnow(),
            len(cards),
        ),
    )
    run_id = int(cur.lastrowid or 0)
    conn.commit()
    embedder = (
        Embedder(embedding, conn, run_id, progress)
        if uses_embeddings and embedding
        else None
    )
    session = ChatSession(chat, conn, run_id, progress) if uses_chat and chat else None
    try:
        results = plugin.run(
            PluginContext(
                conn=conn,
                cards=cards,
                as_of=as_of,
                embedder=embedder,
                chat=session,
                progress=progress,
            ),
            params,
        )
    except Exception as exc:
        conn.execute(
            "UPDATE plugin_runs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
            (f"{type(exc).__name__}: {exc}", utcnow(), run_id),
        )
        conn.commit()
        raise
    finally:
        if session is not None:
            session.close()
    conn.executemany(
        "INSERT INTO plugin_results (run_id, card_id, value, reason, detail) VALUES (?, ?, ?, ?, ?)",
        [
            (
                run_id,
                r.card_id,
                r.value,
                r.reason,
                json.dumps(r.detail) if r.detail else None,
            )
            for r in results
        ],
    )
    conn.execute(
        "UPDATE plugin_runs SET status = 'ok', finished_at = ?, rows_out = ? WHERE id = ?",
        (utcnow(), len(results), run_id),
    )
    conn.commit()
    return run_id, results


def runs(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT id, plugin, version, kind, status, cards_in, rows_out, input_seq, input_op, build_id,"
            " started_at, error, params FROM plugin_runs ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    ]


def results(
    conn: sqlite3.Connection, run_id: int, limit: int | None = None
) -> list[dict[str, Any]]:
    sql = (
        "SELECT r.value, c.short_link AS ref, c.name, b.name AS board, r.reason FROM plugin_results r"
        " LEFT JOIN eff_cards c ON c.id = r.card_id LEFT JOIN boards b ON b.id = c.board_id"
        " WHERE r.run_id = ? ORDER BY r.value DESC, c.name"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in conn.execute(sql, (run_id,))]
