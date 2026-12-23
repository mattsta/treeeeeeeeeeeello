"""Card text composition (templates) and embeddings via audited profiles.

What a card "says" to a model is an explicit, recorded *template* — a
composition of its levels (board › list › title, description, checklists,
comments). Every vector row records its profile, template and purpose
(query / document / clustering, each with the model's published prompt), so
any result can be explained and reproduced. Input is never truncated: units
are token-counted with the model's own tokenizer first, and anything over the
profile's context is reported as an error.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
import sqlite_vec

from .. import markdown
from ..embedding import server
from ..embedding.profiles import EmbeddingProfile
from ..models import InvalidVectors, ModelClient, ModelError
from ..store import body_text, utcnow
from . import subdocs

BATCH = 16
log = logging.getLogger("treeeeeeeeeeeello.embed")

TEMPLATES: dict[str, str] = {
    "T0": "title",
    "T1": "list › title",
    "T2": "board › list › title (+ labels)",
    "T3": "T2 + description",
    "T4": "T3 + checklists (with done state)",
    "T5": "T4 + comments",
}
DEFAULT_TEMPLATE = "T3"
# Card vectors pooled from independently embedded sub-documents (subdocs.py);
# usable wherever a composed template is.
ALL_TEMPLATES: dict[str, str] = {**TEMPLATES, **subdocs.POOLED}


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def load_extension(conn: sqlite3.Connection) -> str:
    """Load sqlite-vec into this connection (once); returns its version."""
    try:
        return conn.execute("SELECT vec_version()").fetchone()[0]
    except sqlite3.OperationalError:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return conn.execute("SELECT vec_version()").fetchone()[0]


def card_context(
    conn: sqlite3.Connection, card_ids: list[str]
) -> dict[str, dict[str, list[str]]]:
    """Checklist lines and comments per card, for templates T4/T5."""
    marks = ", ".join("?" for _ in card_ids) or "NULL"
    out: dict[str, dict[str, list[str]]] = {
        cid: {"checklists": [], "comments": []} for cid in card_ids
    }
    for row in conn.execute(
        f"SELECT cl.card_id, cl.name AS checklist, i.name AS item, i.state FROM checklists cl"
        f" JOIN eff_check_items i ON i.checklist_id = cl.id WHERE cl.card_id IN ({marks}) AND cl.deleted = 0"
        f" ORDER BY cl.pos, i.pos",
        card_ids,
    ):
        out[row["card_id"]]["checklists"].append(
            f"[{'x' if row['state'] == 'complete' else ' '}] {row['checklist']}: {row['item']}"
        )
    for row in conn.execute(
        f"SELECT card_id, text FROM comments WHERE card_id IN ({marks}) ORDER BY date",
        card_ids,
    ):
        text = markdown.unescape_trello(row["text"] or "").strip()
        if text:
            out[row["card_id"]]["comments"].append(text)
    return out


def compose(
    card: dict[str, Any], template: str, context: dict[str, list[str]] | None = None
) -> str:
    """The exact text a card contributes under a template."""
    if template not in TEMPLATES:
        raise ValueError(
            f"unknown template {template!r}; use one of {', '.join(ALL_TEMPLATES)}"
        )
    title = (card.get("name") or "").strip()
    if template == "T0":
        return title
    if template == "T1":
        return f"{card.get('list') or ''} › {title}"
    head = f"{card.get('board') or ''} › {card.get('list') or ''} › {title}"
    if card.get("labels"):
        head += "\nLabels: " + ", ".join(card["labels"])
    parts = [head]
    if template in ("T3", "T4", "T5"):
        desc = markdown.unescape_trello(card.get("description") or "").strip()
        if desc:
            parts.append(desc)
    ctx = context or {}
    if template in ("T4", "T5") and ctx.get("checklists"):
        parts.append("Checklists:\n" + "\n".join(ctx["checklists"]))
    if template == "T5" and ctx.get("comments"):
        parts.append("Comments:\n" + "\n\n".join(ctx["comments"]))
    return "\n\n".join(parts)


@dataclass
class Embedder:
    """Embeds through one audited profile; every request is recorded in model_calls."""

    profile: EmbeddingProfile
    conn: sqlite3.Connection
    run_id: int | None = None
    progress: Callable[..., None] = lambda *_: (
        None
    )  # progress(message, done=None, total=None)
    label: str = (
        ""  # context prefix for recorded call purposes (e.g. "synthetic X build 3")
    )

    @property
    def client(self) -> ModelClient:
        """A recording client; starts the profile's llama-server on first use."""
        if not server.healthy(self.profile):
            if self.profile.data_dir is None:
                raise ModelError(
                    f"{self.profile.name}: server not running; start it with `embed serve`"
                )
            self.progress(f"starting llama-server for {self.profile.name}")
            server.start(self.profile.data_dir, self.profile)
        return ModelClient(self.profile.model_config(), self.conn, self.run_id)

    def _over_length(
        self, items: dict[str, str], purpose: str
    ) -> list[tuple[str, int]]:
        prefix = self.profile.prompt(purpose)
        return [
            (key, n)
            for key, text in items.items()
            if (n := server.tokenize_count(self.profile, prefix + text))
            > self.profile.context
        ]

    def _check_lengths(self, items: dict[str, str], purpose: str) -> None:
        over = self._over_length(items, purpose)
        if over:
            listed = ", ".join(f"{k} ({n} tokens)" for k, n in over[:10])
            raise ModelError(
                f"{len(over)} input(s) exceed {self.profile.name}'s context of {self.profile.context} "
                f"tokens and would need chunking (never truncated): {listed}"
            )

    def embed_items(
        self,
        items: dict[str, str],
        card_of: dict[str, str],
        template: str,
        purpose: str = "document",
        skip_over_length: bool = False,
    ) -> dict[str, int]:
        """{item_key: embeddings.id}, embedding only items whose exact text isn't stored yet.

        Over-length input raises, unless skip_over_length: then those items are left
        out and listed in `self.skipped` (never truncated)."""
        self.skipped: list[tuple[str, int]] = []
        self.invalid: list[
            str
        ] = []  # keys whose vectors stayed invalid after recovery (not stored)
        prefix = self.profile.prompt(purpose)
        have = {
            r["item_key"]: r["id"]
            for r in self.conn.execute(
                "SELECT id, item_key, source_hash FROM embeddings WHERE profile = ? AND template = ? AND purpose = ?",
                (self.profile.name, template, purpose),
            )
            if r["item_key"] in items
            and r["source_hash"] == text_hash(items[r["item_key"]])
        }
        todo = [k for k in items if k not in have]
        if not todo:
            return have
        client = self.client  # starts the server if needed (tokenizing uses it too)
        self.progress(
            f"{self.profile.name} {template}/{purpose}: checking {len(todo)} new inputs fit the "
            f"{self.profile.context}-token context (counted with the model's tokenizer)"
        )
        if skip_over_length:
            self.skipped = self._over_length({k: items[k] for k in todo}, purpose)
            skip = {k for k, _ in self.skipped}
            todo = [k for k in todo if k not in skip]
        else:
            self._check_lengths({k: items[k] for k in todo}, purpose)
        batches = (len(todo) + BATCH - 1) // BATCH
        for start in range(0, len(todo), BATCH):
            chunk = todo[start : start + BATCH]
            purpose_label = (
                f"{self.label + ' · ' if self.label else ''}embed {self.profile.name} {template}/{purpose}"
                f" batch {start // BATCH + 1}/{batches}"
            )
            results = self._embed_batch(
                client,
                [prefix + items[k] for k in chunk],
                [card_of[k] for k in chunk],
                purpose_label,
            )
            for key, result in zip(chunk, results):
                if (
                    result is None
                ):  # invalid even after recovery: reported, never stored
                    self.invalid.append(key)
                    continue
                call_id, vec = result
                cur = self.conn.execute(
                    "INSERT OR REPLACE INTO embeddings (item_key, card_id, profile, template, purpose, source_hash,"
                    " text_hash, prefix, dims, vector, call_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key,
                        card_of[key],
                        self.profile.name,
                        template,
                        purpose,
                        text_hash(items[key]),
                        text_hash(prefix + items[key]),
                        prefix,
                        len(vec),
                        sqlite_vec.serialize_float32(vec),
                        call_id,
                        utcnow(),
                    ),
                )
                have[key] = int(cur.lastrowid or 0)
            self.conn.commit()
            self.progress(
                f"{purpose_label}: {len(chunk)} inputs", start // BATCH + 1, batches
            )
        return have

    def _embed_batch(
        self, client: ModelClient, texts: list[str], card_ids: list[str], label: str
    ) -> list[tuple[int, list[float]] | None]:
        """(call_id, vector) per text, or None where no valid vector could be had.

        Invalid vectors (null/NaN) are thrown away, never stored. Known cause: after
        a very long input, llama.cpp's Metal backend can return NaN for the requests
        that follow, while a fresh server embeds the same inputs correctly. So:
        restart the server and retry the batch; if still invalid, retry each input
        alone (restarting after any failure). Every step is reported and logged."""
        try:
            call_id, vectors = client.embed(texts, sorted(set(card_ids)), label)
            return [(call_id, v) for v in vectors]
        except InvalidVectors as exc:
            self._recover(
                f"{label}: invalid vectors for {len(exc.indices)} of {len(texts)} inputs "
                f"(call #{exc.call_id}, discarded); restarting the model server and retrying"
            )
        try:
            call_id, vectors = client.embed(
                texts, sorted(set(card_ids)), f"{label} (retry after restart)"
            )
            return [(call_id, v) for v in vectors]
        except InvalidVectors as exc:
            self._recover(
                f"{label}: still invalid after restart (call #{exc.call_id}, discarded); "
                f"retrying the {len(texts)} inputs one at a time"
            )
        out: list[tuple[int, list[float]] | None] = []
        for i, (text, card_id) in enumerate(zip(texts, card_ids)):
            result = None
            for attempt in (1, 2):
                try:
                    call_id, [vector] = client.embed(
                        [text], [card_id], f"{label} (input {i + 1} alone)"
                    )
                    result = (call_id, vector)
                    break
                except InvalidVectors as exc:
                    self._recover(
                        f"{label}: input {i + 1} invalid alone (call #{exc.call_id}, attempt {attempt}); "
                        "restarting the model server"
                    )
            if result is None:
                log.error(
                    "%s: input %d stays invalid after recovery; skipped (not stored)",
                    label,
                    i + 1,
                )
            out.append(result)
        return out

    def _recover(self, message: str) -> None:
        log.warning(message)
        self.progress(message)
        if self.profile.data_dir is None:
            raise ModelError(
                f"{message}: cannot restart a server this app did not start"
            )
        server.restart(self.profile.data_dir, self.profile)

    def embed_cards(
        self,
        cards: list[dict[str, Any]],
        template: str = DEFAULT_TEMPLATE,
        purpose: str = "document",
        skip_over_length: bool = False,
    ) -> dict[str, int]:
        """{card_id: embeddings.id} for each card's text under a template. Sub-document
        templates (U-…) never skip: their chunks fit the model by construction."""
        if subdocs.is_pooled(template):
            return subdocs.embed_pooled(self, cards, template, purpose)
        ctx = (
            card_context(self.conn, [c["id"] for c in cards])
            if template in ("T4", "T5")
            else {}
        )
        items = {c["id"]: compose(c, template, ctx.get(c["id"])) for c in cards}
        return self.embed_items(
            items, {k: k for k in items}, template, purpose, skip_over_length
        )

    def embed_query(self, text: str) -> list[float]:
        client = self.client
        self._check_lengths({"query": text}, "query")
        _, [vector] = client.embed(
            [self.profile.prompt("query") + text],
            [],
            f"embed {self.profile.name} query {text[:40]!r}",
        )
        return vector


def _in(ids: list[int]) -> str:
    return ", ".join("?" for _ in ids) or "NULL"


def nearest(
    conn: sqlite3.Connection, vector: list[float], embedding_ids: dict[str, int], k: int
) -> list[tuple[str, float]]:
    """Cosine similarity of `vector` against the given embeddings, best first
    (sqlite-vec's vec_distance_cosine over the stored float32 blobs)."""
    load_extension(conn)
    by_row = {v: c for c, v in embedding_ids.items()}
    ids = list(by_row)
    rows = conn.execute(
        f"SELECT id, vec_distance_cosine(vector, ?) AS d FROM embeddings WHERE id IN ({_in(ids)})"
        " ORDER BY d LIMIT ?",
        [sqlite_vec.serialize_float32(vector), *ids, k],
    )
    return [(by_row[r[0]], 1.0 - r[1]) for r in rows]


def vectors_for(
    conn: sqlite3.Connection, embedding_ids: dict[str, int]
) -> dict[str, list[float]]:
    load_extension(conn)
    by_row = {v: c for c, v in embedding_ids.items()}
    ids = list(by_row)
    return {
        by_row[i]: json.loads(v)
        for i, v in conn.execute(
            f"SELECT id, vec_to_json(vector) FROM embeddings WHERE id IN ({_in(ids)})",
            ids,
        )
    }


def matrix(
    conn: sqlite3.Connection, embedding_ids: dict[str, int]
) -> tuple[list[str], np.ndarray]:
    """Keys and their vectors as an (n, dims) float32 matrix (for clustering)."""
    by_row = {v: c for c, v in embedding_ids.items()}
    ids = list(by_row)
    rows = conn.execute(
        f"SELECT id, vector FROM embeddings WHERE id IN ({_in(ids)})", ids
    ).fetchall()
    keys = [by_row[r[0]] for r in rows]
    data = (
        np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        if rows
        else np.zeros((0, 0), np.float32)
    )
    return keys, data


def verify(conn: sqlite3.Connection, tolerance: float = 1e-5) -> dict[str, Any]:
    """Re-check every stored vector against the verbatim response in model_calls;
    pooled sub-document card vectors are recomputed from their members."""
    load_extension(conn)
    checked, mismatched, unverifiable = 0, [], 0
    calls: dict[int, tuple[list[str], dict[int, list[float]]]] = {}
    for row in conn.execute(
        "SELECT id, item_key, text_hash, call_id, vec_to_json(vector) AS v FROM embeddings"
        " WHERE call_id IS NOT NULL"
    ):
        if row["call_id"] not in calls:
            call = conn.execute(
                "SELECT request_body, response_body FROM model_calls WHERE id = ?",
                (row["call_id"],),
            ).fetchone()
            if call is None:
                unverifiable += 1
                continue
            inputs = json.loads(body_text(call["request_body"]))["input"]
            data = {
                d["index"]: d["embedding"]
                for d in json.loads(body_text(call["response_body"]))["data"]
            }
            calls[row["call_id"]] = (inputs, data)
        inputs, data = calls[row["call_id"]]
        # Identical texts can appear more than once in a batch, and the runtime's output for
        # them differs slightly by batch position; the stored vector must match one of them.
        positions = [
            i
            for i, t in enumerate(inputs)
            if text_hash(t) == row["text_hash"] and i in data
        ]
        checked += 1
        stored = json.loads(row["v"])
        if not any(
            max(abs(a - b) for a, b in zip(stored, data[i])) <= tolerance
            for i in positions
        ):
            mismatched.append(row["item_key"])
    return {
        "checked": checked,
        "mismatched": len(mismatched),
        "unverifiable": unverifiable,
        "mismatched_items": mismatched[:20],
        "pooled": subdocs.verify(conn, tolerance),
    }
