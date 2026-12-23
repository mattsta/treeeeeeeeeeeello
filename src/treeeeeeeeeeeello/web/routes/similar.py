"""Similar cards in the card panel, remembered per card."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ...plugins import semantic
from ...plugins.vectors import DEFAULT_TEMPLATE
from ..deps import DB, Web, utcnow_minus

SIMILAR_TTL_S = (
    3600  # similar cards are recomputed after this, or when the card itself changes
)
SIMILAR_KEPT = 5000  # cards whose similar-cards result is remembered


def register(app: FastAPI, web: Web) -> None:
    similar_cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
    similar_lock = threading.Lock()

    def card_text_hash(conn: sqlite3.Connection, card_id: str) -> str:
        row = conn.execute(
            "SELECT name, description FROM eff_cards WHERE id = ?", (card_id,)
        ).fetchone()
        return hashlib.sha1(
            json.dumps(tuple(row) if row else None).encode()
        ).hexdigest()

    @app.get("/c/{card_id}/similar", response_class=HTMLResponse)
    def card_similar(
        request: Request,
        ctx: DB,
        card_id: str,
        template: str = DEFAULT_TEMPLATE,
        refresh: bool = False,
    ):
        """Similar cards, remembered per card: opening a panel shows the last result
        at once (with its age) unless the card's own text changed or it is older
        than SIMILAR_TTL_S. Only then (or on Refresh) are the models asked again,
        so opening panels never floods the model lane."""
        if web.read_only:
            return web.render(
                request,
                "_semantic_results.html",
                r=None,
                q=None,
                reason=(
                    "Similar cards are off in read-only mode: every model call is recorded, which needs writes."
                ),
            )
        key, text = (card_id, template), card_text_hash(ctx.conn, card_id)
        with similar_lock:
            cached = similar_cache.get(key)
        fresh = (
            cached is not None
            and cached["text"] == text
            and time.time() - cached["at"] < SIMILAR_TTL_S
        )
        if fresh and not refresh:
            return web.render(
                request,
                "_semantic_results.html",
                r=cached["r"],
                q=None,
                reason=None,
                compact=True,
                cached_at=datetime.fromtimestamp(cached["at"], UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                card_id=card_id,
            )
        profiles = web.all_profiles()

        def work(jc):
            r = semantic.similar_to(
                jc.conn, profiles, card_id, template, progress=jc.progress
            )
            with similar_lock:
                similar_cache[key] = {"r": r, "text": text, "at": time.time()}
                similar_cache.move_to_end(key)
                while len(similar_cache) > SIMILAR_KEPT:
                    similar_cache.popitem(last=False)
            return {"r": r}

        job = web.jobs.submit(
            "similar",
            f"similar|{card_id}|{template}|{text}|{time.time() if refresh else ''}",
            f"similar cards to {card_id[-8:]} · {template} · {len(profiles)} models",
            work,
            {"card": card_id, "template": template},
        )
        if (
            job.status == "done"
        ):  # a job that ran before the cache was filled (or was evicted)
            return web.render(
                request,
                "_semantic_results.html",
                **job.result,
                q=None,
                reason=None,
                compact=True,
                cached_at=utcnow_minus(0),
                card_id=card_id,
            )
        return web.render(
            request,
            "_job_wait.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            url=str(request.url.remove_query_params("refresh")),
        )
