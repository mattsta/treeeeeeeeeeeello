"""What the CLI and the web both offer about embedding models: their state, how many
cards have current vectors, embedding what is missing, the audit, and the exact text
a card contributes. Everything returns data; showing it is up to the caller.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

from .. import query
from ..config import AppConfig
from ..models import ModelError
from ..plugins import cards as plugin_cards
from ..plugins import subdocs, vectors
from ..plugins.units import iter_units
from . import reference, server
from .audit import audit_profile
from .profiles import PURPOSES, EmbeddingProfile, from_config

Progress = Callable[..., None]
EMBED_PURPOSES = ("document", "clustering")  # what cards are embedded for


def quiet(*_: object) -> None:
    """Progress nobody watches."""


def status(config: AppConfig) -> list[dict[str, Any]]:
    """Every configured profile, its model file and its server."""
    default, profiles = from_config(config)
    return [
        {
            "profile": p.name,
            "default": p.name == default,
            "reference": p.reference,
            "port": p.port,
            "context": p.context,
            "pooling": p.pooling,
            "prompts": p.prompts,
            "pid": server.running_pid(config.data_dir, p),
            "healthy": server.healthy(p),
            "model_file": str(p.gguf),
            "present": p.gguf.exists(),
        }
        for p in profiles.values()
    ]


# --- coverage: which cards have current vectors --------------------------------------


def coverage(
    conn: sqlite3.Connection,
    profiles: Iterable[EmbeddingProfile],
    boards: list[str] | None = None,
    status: str = "open",
    progress: Progress = quiet,
) -> list[dict[str, Any]]:
    """Per profile, template and purpose: how many cards in scope have a vector of
    their current text, how many only one of an earlier text (stale), and how many
    none (missing). Listed: every combination with stored vectors, and the default
    template. Reads the store only; no model is asked."""
    profiles = list(profiles)
    progress("reading the cards")
    cards = plugin_cards.load(conn, boards=boards, status=status)
    default = (vectors.DEFAULT_TEMPLATE, "document")
    used = {
        p.name: {
            (r["template"], r["purpose"])
            for r in conn.execute(
                "SELECT DISTINCT template, purpose FROM embeddings WHERE profile = ?",
                (p.name,),
            )
            if r["template"] in vectors.ALL_TEMPLATES
        }
        | {default}
        for p in profiles
    }
    composed: dict[str, dict[str, str]] = {}
    sources: dict[str, list[tuple[str, str, str]]] | None = None
    out = []
    for i, p in enumerate(profiles):
        progress(f"comparing stored vectors of {p.name}", i, len(profiles))
        for template, purpose in sorted(used[p.name]):
            if subdocs.is_pooled(template):
                if sources is None:
                    sources = _sources(conn, cards, p.data_dir)
                wanted = _pooled_hashes(conn, p, cards, sources, template, purpose)
            else:
                if template not in composed:
                    composed[template] = _composed_hashes(conn, cards, template)
                wanted = composed[template]
            stored: dict[str, set[str]] = {}
            for r in conn.execute(
                "SELECT item_key, source_hash FROM embeddings"
                " WHERE profile = ? AND template = ? AND purpose = ?",
                (p.name, template, purpose),
            ):
                stored.setdefault(r["item_key"], set()).add(r["source_hash"])
            current = sum(
                1 for c in cards if wanted.get(c["id"]) in stored.get(c["id"], ())
            )
            missing = sum(1 for c in cards if c["id"] not in stored)
            out.append(
                {
                    "profile": p.name,
                    "template": template,
                    "purpose": purpose,
                    "cards": len(cards),
                    "current": current,
                    "stale": len(cards) - current - missing,
                    "missing": missing,
                }
            )
    return out


def _composed_hashes(
    conn: sqlite3.Connection, cards: list[dict[str, Any]], template: str
) -> dict[str, str]:
    context = (
        vectors.card_context(conn, [c["id"] for c in cards])
        if template in ("T4", "T5")
        else {}
    )
    return {
        c["id"]: vectors.text_hash(vectors.compose(c, template, context.get(c["id"])))
        for c in cards
    }


def _sources(
    conn: sqlite3.Connection, cards: list[dict[str, Any]], data_dir: Path | None
) -> dict[str, list[tuple[str, str, str]]]:
    found: dict[str, list[tuple[str, str, str]]] = {c["id"]: [] for c in cards}
    for unit in iter_units(conn, list(found), data_dir):
        if unit.kind != "title":
            found[unit.card_id].append((unit.kind, unit.source_id, unit.text))
    return found


def _pooled_hashes(
    conn: sqlite3.Connection,
    p: EmbeddingProfile,
    cards: list[dict[str, Any]],
    sources: dict[str, list[tuple[str, str, str]]],
    template: str,
    purpose: str,
) -> dict[str, str]:
    """{card id: the source_hash its pooled vector has if it is current}. A card that
    changed since it was chunked is left out. The card hash is the one subdocs.build
    stores; tests/test_embedding_tools.py fails if the two ever differ."""
    chunker = subdocs.parse(template)[1]
    size, context = subdocs.CHUNKERS[chunker]
    extra = [] if context == "location" else [context]
    prompts = [p.prompt(x) for x in PURPOSES]
    embedded = {
        (r["item_key"], r["source_hash"])
        for r in conn.execute(
            "SELECT item_key, source_hash FROM embeddings"
            " WHERE profile = ? AND template = ? AND purpose = ?",
            (p.name, subdocs.unit_template(chunker), purpose),
        )
    }
    units: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute(
        "SELECT card_id, card_hash, unit_key AS key, text FROM units"
        " WHERE profile = ? AND chunker = ?",
        (p.name, chunker),
    ):
        units.setdefault(r["card_id"], []).append(r)
    out = {}
    for c in cards:
        card_hash = subdocs._hash(
            [
                subdocs.head_text(c, context),
                sources[c["id"]],
                chunker,
                size,
                *extra,
                p.context,
                prompts,
            ]
        )
        present = [
            _Unit(r["key"], r["text"])
            for r in units.get(c["id"], ())
            if r["card_hash"] == card_hash
            and (r["key"], vectors.text_hash(r["text"])) in embedded
        ]
        if present:
            out[c["id"]] = subdocs._members_hash(template, present)  # type: ignore[arg-type]
    return out


class _Unit:
    """The two fields of a sub-document that its card's hash covers."""

    __slots__ = ("key", "text")

    def __init__(self, key: str, text: str):
        self.key, self.text = key, text


# --- embedding cards ------------------------------------------------------------------


def embed_cards(
    conn: sqlite3.Connection,
    profile: EmbeddingProfile,
    template: str,
    purpose: str = "document",
    boards: list[str] | None = None,
    status: str = "open",
    skip_long: bool = False,
    progress: Progress = quiet,
) -> dict[str, Any]:
    """Store vectors for every card in scope; only new or changed text is sent.
    A text longer than the model's context is an error, unless `skip_long`: then
    those cards are left out and listed (never truncated)."""
    if template not in vectors.ALL_TEMPLATES and not subdocs.is_pooled(template):
        raise ValueError(
            f"unknown template {template!r}; use one of {', '.join(vectors.ALL_TEMPLATES)}"
        )
    if purpose not in EMBED_PURPOSES:
        raise ValueError(
            f"unknown purpose {purpose!r}; use one of {', '.join(EMBED_PURPOSES)}"
        )
    cards = plugin_cards.load(conn, boards=boards, status=status)
    before = conn.execute("SELECT max(id) FROM model_calls").fetchone()[0] or 0
    embedder = vectors.Embedder(profile, conn, progress=progress)
    stored = embedder.embed_cards(cards, template, purpose, skip_over_length=skip_long)
    [calls] = conn.execute(
        "SELECT count(*) FROM model_calls WHERE id > ?", (before,)
    ).fetchone()
    return {
        "profile": profile.name,
        "template": template,
        "purpose": purpose,
        "cards": len(cards),
        "embedded": len(stored),
        "calls": calls,
        "too_long": [{"card": k, "tokens": n} for k, n in embedder.skipped],
        "invalid": embedder.invalid,
    }


# --- what a card contributes ------------------------------------------------------------


def card_templates(conn: sqlite3.Connection, card_id: str) -> list[dict[str, str]]:
    """A card's exact text under each template, before the model's prompt."""
    found = plugin_cards.load_by_ids(conn, [card_id])
    if not found:
        raise LookupError(f"no card {card_id!r}")
    context = vectors.card_context(conn, [card_id]).get(card_id)
    return [
        {
            "template": key,
            "composition": composition,
            "text": vectors.compose(found[0], key, context),
        }
        for key, composition in vectors.TEMPLATES.items()
    ]


def card_units(
    conn: sqlite3.Connection, card_id: str, profile: str | None = None
) -> list[dict[str, Any]]:
    """A card's stored sub-documents, with their exact text."""
    return query.rows(
        conn,
        "SELECT profile, chunker, unit_key, kind, idx, of_n, char_start, char_end, tokens, text"
        " FROM units WHERE card_id = ? AND (? IS NULL OR profile = ?)"
        " ORDER BY profile, chunker, kind = 'head' DESC, kind, source_id, idx",
        (card_id, profile, profile),
    )


def unit_totals(
    conn: sqlite3.Connection, profile: str | None = None
) -> list[dict[str, Any]]:
    """Stored sub-documents per profile, chunker and kind."""
    return query.rows(
        conn,
        "SELECT profile, chunker, kind, COUNT(*) AS units, COUNT(DISTINCT source_id) AS sources,"
        " COUNT(DISTINCT card_id) AS cards, MAX(of_n) AS max_chunks, MAX(tokens) AS max_tokens,"
        " CAST(AVG(tokens) AS INTEGER) AS avg_tokens FROM units"
        " WHERE ? IS NULL OR profile = ?"
        " GROUP BY profile, chunker, kind ORDER BY profile, chunker, kind",
        (profile, profile),
    )


# --- audit --------------------------------------------------------------------------------


def audit(
    store_conn: sqlite3.Connection,
    read_conn: sqlite3.Connection,
    data_dir: Path,
    profiles: list[EmbeddingProfile],
    sample: int = 24,
    threshold: float = 0.99,
    progress: Progress = quiet,
) -> list[dict[str, Any]]:
    """Does each profile work? One report per profile; one that can't be checked is a
    FAIL with its error, and the others are still checked."""
    out = []
    for profile in profiles:
        try:
            progress(f"{profile.name}: starting its server if it is not running")
            server.start(data_dir, profile)
            out.append(
                audit_profile(
                    store_conn,
                    read_conn,
                    data_dir,
                    profile,
                    sample,
                    threshold,
                    progress=progress,
                )
            )
        except (
            ModelError,  # server.ServerError is one
            reference.ReferenceError,
            httpx.HTTPError,
            subprocess.SubprocessError,
            OSError,
            ValueError,
        ) as exc:
            out.append(
                {"profile": profile.name, "verdict": "FAIL", "error": str(exc)[:500]}
            )
    return out
