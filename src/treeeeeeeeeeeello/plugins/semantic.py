"""Semantic search and similar-card lookup across every embedding profile.

Each profile embeds the query with its published query prompt and compares it
with card vectors made from its document prompt (asymmetric retrieval, as the
model cards specify); similar-card lookups compare document vectors with each
other. Results are returned per profile, plus how many profiles agree on each
card, so model differences are visible rather than hidden behind one choice.
Every model request goes through the Embedder and is recorded in model_calls.

Strategies (the `template` argument):
- T0–T5: one vector per card from its composed text;
- U-mean / U-head / U-mean/md / U-mean/md512c: one pooled vector per card from its sub-documents;
- U-max: every sub-document is ranked, and a card scores its best-matching one
  (MaxP). Each hit then says which sub-document matched (kind, chunk, span, text).
  For similar cards, the anchor card's U-mean vector is the query.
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
from . import subdocs
from .vectors import ALL_TEMPLATES, DEFAULT_TEMPLATE, Embedder, nearest, vectors_for

# Everything search, similar and eval accept.
STRATEGIES: dict[str, str] = {**ALL_TEMPLATES, **subdocs.MAXP}

Hit = tuple[
    str, float, dict[str, Any] | None
]  # card id, similarity, matched sub-document


def check(template: str) -> None:
    if template not in STRATEGIES:
        raise ValueError(
            f"unknown template {template!r}; use one of {', '.join(STRATEGIES)}"
        )


def _decorate(
    conn: sqlite3.Connection, per_profile: dict[str, list[Hit]]
) -> dict[str, Any]:
    ids = sorted({cid for hits in per_profile.values() for cid, _, _ in hits})
    cards = {c["id"]: c for c in card_rows.load_by_ids(conn, ids)}
    agreement = Counter(cid for hits in per_profile.values() for cid, _, _ in hits)
    return {
        "profiles": {
            name: [
                {
                    "card": cards.get(cid, {"id": cid, "name": "(missing)"}),
                    "similarity": round(sim, 4),
                    "agreement": agreement[cid],
                    "matched": matched,
                }
                for cid, sim, matched in hits
            ]
            for name, hits in per_profile.items()
        },
        "agreement": {cid: n for cid, n in agreement.items()},
    }


class Ranker:
    """One profile × strategy, prepared once (card or sub-document vectors
    embedded/loaded), then asked any number of queries."""

    def __init__(self, embedder: Embedder, cards: list[dict[str, Any]], template: str):
        check(template)
        self.embedder, self.template, self.conn = embedder, template, embedder.conn
        self.maxp = template in subdocs.MAXP
        if self.maxp:
            self.unit_ids, self.subs = subdocs.embed_units(
                embedder, cards, subdocs.DEFAULT_CHUNKER, "document"
            )
            self.ids = embedder.embed_cards(
                cards, "U-mean", "document"
            )  # anchors for similar cards
        else:
            self.ids = embedder.embed_cards(
                cards, template, "document", skip_over_length=True
            )
        self.skipped = len(cards) - len(self.ids)

    def query(
        self, vector: list[float], k: int, exclude: str | None = None
    ) -> list[Hit]:
        if self.maxp:
            return [
                (cid, sim, subdocs.matched_view(sub))
                for cid, sim, sub in subdocs.best_units(
                    self.conn, vector, self.unit_ids, self.subs, k, exclude=exclude
                )
            ]
        hits = nearest(self.conn, vector, self.ids, k + (1 if exclude else 0))
        return [(cid, sim, None) for cid, sim in hits if cid != exclude][:k]

    def text(self, text: str, k: int) -> list[Hit]:
        return self.query(self.embedder.embed_query(text), k)

    def like(self, card_id: str, k: int) -> list[Hit]:
        """Cards similar to one card: its own vector (U-max: its U-mean vector) is the query."""
        if card_id not in self.ids:
            raise ModelError(
                "this card exceeds the model's context under this template (not truncated)"
            )
        return self.query(
            vectors_for(self.conn, {card_id: self.ids[card_id]})[card_id],
            k,
            exclude=card_id,
        )


def search(
    conn: sqlite3.Connection,
    profiles: list[EmbeddingProfile],
    text: str,
    template: str = DEFAULT_TEMPLATE,
    k: int = 10,
    status: str = "open",
    progress: Callable[..., None] = lambda *_: None,
) -> dict[str, Any]:
    """Top-k cards per profile for a free-text query; errors are reported per profile."""
    check(template)
    cards = card_rows.load(conn, status=status)
    per_profile: dict[str, list[Hit]] = {}
    errors: dict[str, str] = {}
    calls: dict[str, int | None] = {}
    for i, profile in enumerate(profiles):
        step = nested(progress, i, len(profiles), profile.name)
        step(f"vectors for {len(cards)} cards ({template}; embedding any that are new)")
        embedder = Embedder(profile, conn, label=f"search {text[:40]!r}", progress=step)
        try:
            ranker = Ranker(embedder, cards, template)
            per_profile[profile.name] = ranker.text(text, k)
            # The query embedding was the last call recorded on this connection.
            calls[profile.name] = conn.execute(
                "SELECT max(id) FROM model_calls"
            ).fetchone()[0]
        except ModelError as exc:
            errors[profile.name] = str(exc)
    out = _decorate(conn, per_profile)
    out.update(
        {
            "errors": errors,
            "query_calls": calls,
            "template": template,
            "k": k,
            "cards_searched": len(cards),
            "strategy": STRATEGIES[template],
        }
    )
    return out


def similar_to(
    conn: sqlite3.Connection,
    profiles: list[EmbeddingProfile],
    card_id: str,
    template: str = DEFAULT_TEMPLATE,
    k: int = 5,
    progress: Callable[..., None] = lambda *_: None,
) -> dict[str, Any]:
    """Cards most similar to one card (document vs document), per profile."""
    check(template)
    cards = card_rows.load(conn, status="open")
    anchor = (
        next((c for c in cards if c["id"] == card_id), None)
        or card_rows.load_by_ids(conn, [card_id])[0]
    )
    if all(c["id"] != card_id for c in cards):
        cards.append(anchor)
    per_profile: dict[str, list[Hit]] = {}
    errors: dict[str, str] = {}
    for i, profile in enumerate(profiles):
        step = nested(progress, i, len(profiles), profile.name)
        step(f"vectors for {len(cards)} cards ({template}; embedding any that are new)")
        embedder = Embedder(
            profile,
            conn,
            label=f"similar to {anchor.get('short_link') or card_id}",
            progress=step,
        )
        try:
            per_profile[profile.name] = Ranker(embedder, cards, template).like(
                card_id, k
            )
        except ModelError as exc:
            errors[profile.name] = str(exc)
    out = _decorate(conn, per_profile)
    out.update(
        {
            "errors": errors,
            "template": template,
            "k": k,
            "strategy": STRATEGIES[template],
        }
    )
    return out
