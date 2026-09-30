"""Embedding-backed plugins. They reach models only through `ctx.embedder`
(an audited llama.cpp profile), so every request and response is recorded
verbatim in `model_calls` and linked to the run and the cards involved."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import refs
from .base import PluginContext, PluginError, Result
from .cards import load_by_ids
from .vectors import ALL_TEMPLATES, DEFAULT_TEMPLATE, nearest, vectors_for


@dataclass
class SimilarScorer:
    name: str = "similar"
    version: str = "2"
    kind: str = "scorer"
    uses_embeddings: bool = True
    description: str = (
        "Semantic similarity to a query text (query prompt vs card documents) or to another "
        "card (document vs document); 0..1."
    )

    def params_schema(self) -> dict[str, Any]:
        return {
            "properties": {
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "text to compare cards against",
                },
                "like": {
                    "type": "string",
                    "default": "",
                    "description": "a card ref: find cards similar to it",
                },
                "template": {
                    "type": "string",
                    "default": DEFAULT_TEMPLATE,
                    "description": "card text composition: "
                    + "; ".join(f"{k} {v}" for k, v in ALL_TEMPLATES.items()),
                },
                "min": {
                    "type": "number",
                    "default": 0.0,
                    "description": "drop cards below this similarity",
                },
            }
        }

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]:
        embedder = ctx.require_embedder(self.name)
        if bool(params["query"]) == bool(params["like"]):
            raise PluginError(
                "similar: give exactly one of query (text) or like (card ref)"
            )
        template = params["template"]
        ids = embedder.embed_cards(ctx.cards, template, "document")
        exclude = None
        if params["query"]:
            vector = embedder.embed_query(params["query"])
            anchor = f"'{params['query'][:40]}'"
        else:
            exclude = refs.resolve_one(ctx.conn, "card", params["like"])
            anchor_card = (
                next((c for c in ctx.cards if c["id"] == exclude), None)
                or load_by_ids(ctx.conn, [exclude])[0]
            )
            vector = vectors_for(
                ctx.conn, embedder.embed_cards([anchor_card], template, "document")
            )[exclude]
            anchor = f"card {anchor_card.get('short_link') or exclude}"
        return [
            Result(
                card_id,
                round(similarity, 4),
                f"similar {similarity:.2f} to {anchor} ({template})",
            )
            for card_id, similarity in nearest(ctx.conn, vector, ids, k=len(ids))
            if similarity >= params["min"] and card_id != exclude
        ]


MODEL_PLUGINS = [SimilarScorer()]
