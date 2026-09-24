"""Semantic search and similar-card lookup across every embedding profile.

Each profile embeds the query with its published query prompt and compares it
with card vectors made from its document prompt (asymmetric retrieval, as the
model cards specify); similar-card lookups compare document vectors with each
other. Results are returned per profile, plus how many profiles agree on each
card, so model differences are visible rather than hidden behind one choice.
Every model request goes through the Embedder and is recorded in model_calls.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from typing import Any

from ..embedding.profiles import EmbeddingProfile
from ..jobs import nested
from ..models import ModelError
from . import cards as card_rows
from .vectors import DEFAULT_TEMPLATE, Embedder, nearest, vectors_for


def _decorate(conn: sqlite3.Connection, per_profile: dict[str, list[tuple[str, float]]]) -> dict[str, Any]:
    ids = sorted({cid for hits in per_profile.values() for cid, _ in hits})
    cards = {c["id"]: c for c in card_rows.load_by_ids(conn, ids)}
    agreement = Counter(cid for hits in per_profile.values() for cid, _ in hits)
    return {
        "profiles": {name: [{"card": cards.get(cid, {"id": cid, "name": "(missing)"}), "similarity": round(sim, 4),
                             "agreement": agreement[cid]} for cid, sim in hits]
                     for name, hits in per_profile.items()},
        "agreement": {cid: n for cid, n in agreement.items()},
    }


def search(conn: sqlite3.Connection, profiles: list[EmbeddingProfile], text: str, template: str = DEFAULT_TEMPLATE,
           k: int = 10, status: str = "open", progress: Callable[..., None] = lambda *_: None) -> dict[str, Any]:
    """Top-k cards per profile for a free-text query; errors are reported per profile."""
    cards = card_rows.load(conn, status=status)
    per_profile: dict[str, list[tuple[str, float]]] = {}
    errors: dict[str, str] = {}
    calls: dict[str, int | None] = {}
    for i, profile in enumerate(profiles):
        step = nested(progress, i, len(profiles), profile.name)
        step(f"vectors for {len(cards)} cards ({template}; embedding any that are new)")
        embedder = Embedder(profile, conn, label=f"search {text[:40]!r}", progress=step)
        try:
            ids = embedder.embed_cards(cards, template, "document", skip_over_length=True)
            vector = embedder.embed_query(text)
            # The query embedding was the last call recorded on this connection.
            calls[profile.name] = conn.execute("SELECT max(id) FROM model_calls").fetchone()[0]
            per_profile[profile.name] = nearest(conn, vector, ids, k)
        except ModelError as exc:
            errors[profile.name] = str(exc)
    out = _decorate(conn, per_profile)
    out.update({"errors": errors, "query_calls": calls, "template": template, "k": k, "cards_searched": len(cards)})
    return out


def similar_to(conn: sqlite3.Connection, profiles: list[EmbeddingProfile], card_id: str,
               template: str = DEFAULT_TEMPLATE, k: int = 5,
               progress: Callable[..., None] = lambda *_: None) -> dict[str, Any]:
    """Cards most similar to one card (document vs document), per profile."""
    cards = card_rows.load(conn, status="open")
    anchor = next((c for c in cards if c["id"] == card_id), None) or card_rows.load_by_ids(conn, [card_id])[0]
    if all(c["id"] != card_id for c in cards):
        cards.append(anchor)
    per_profile: dict[str, list[tuple[str, float]]] = {}
    errors: dict[str, str] = {}
    for i, profile in enumerate(profiles):
        step = nested(progress, i, len(profiles), profile.name)
        step(f"vectors for {len(cards)} cards ({template}; embedding any that are new)")
        embedder = Embedder(profile, conn, label=f"similar to {anchor.get('short_link') or card_id}",
                            progress=step)
        try:
            ids = embedder.embed_cards(cards, template, "document", skip_over_length=True)
            if card_id not in ids:
                errors[profile.name] = "this card exceeds the model's context under this template (not truncated)"
                continue
            vector = vectors_for(conn, {card_id: ids[card_id]})[card_id]
            hits = nearest(conn, vector, ids, k + 1)
            per_profile[profile.name] = [(cid, sim) for cid, sim in hits if cid != card_id][:k]
        except ModelError as exc:
            errors[profile.name] = str(exc)
    out = _decorate(conn, per_profile)
    out.update({"errors": errors, "template": template, "k": k})
    return out
