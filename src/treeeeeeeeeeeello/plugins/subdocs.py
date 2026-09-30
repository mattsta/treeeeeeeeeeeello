"""Sub-documents: a card as a set of independently embedded units that keep ownership.

A card is split into units (units.py): a *head* (board › list › title +
labels) and its body sources (description, each checklist, each comment,
each stored text attachment). Each body source is chunked at its markdown
structure to a token budget (chunking.py) measured with the model's own
tokenizer, so no input can exceed a model's context: nothing is skipped and
nothing is truncated. Every chunk is a sub-document that records its parent
card, source kind and id, chunk index, and exact character span in the
source, and is embedded on its own (template "U:<chunker>").

Card-level vectors are derived from a card's sub-document vectors by a named
pooling rule, recorded as a template, so every consumer (search, similar,
eval, clustering, the explorer) can use them like any composed template:

    U-mean[/chunker]   mean of all sub-document vectors
    U-head[/chunker]   ½ head + ½ mean of body chunks (head alone if no body)

Pooled rows carry no model call of their own; `verify` recomputes them from
their member sub-document vectors.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
import sqlite_vec

from ..embedding import server
from ..embedding.profiles import PURPOSES, EmbeddingProfile
from ..store import utcnow
from . import chunking
from .units import iter_units

# chunker name -> maximum chunk tokens (None: as large as the model allows)
# chunker name -> (maximum chunk tokens or None for as large as the model allows, context)
# context "location": head and chunk headers say where the card lives ("board › list › title");
# context "card": only the card itself (title), so vectors reflect content, not location.
CHUNKERS: dict[str, tuple[int | None, str]] = {
    "md512": (512, "location"),
    "md": (None, "location"),
    "md512c": (512, "card"),
}
DEFAULT_CHUNKER = (
    "md512"  # retrieval (search, U-max): location context helps match queries
)
CLUSTER_CHUNKER = (
    "md512c"  # clustering: content only, so clusters are topics, not boards
)
CLUSTER_TEMPLATE = "U-mean/md512c"
POOLINGS = {
    "mean": "mean of all sub-document vectors",
    "head": "½ head (board › list › title + labels) + ½ mean of body chunks",
}
POOLED: dict[str, str] = {
    "U-mean": f"sub-documents ({DEFAULT_CHUNKER}), {POOLINGS['mean']}",
    "U-head": f"sub-documents ({DEFAULT_CHUNKER}), {POOLINGS['head']}",
    "U-mean/md": "sub-documents (as large as the model allows), " + POOLINGS["mean"],
    "U-mean/md512c": "sub-documents (md512) with the card's own context only (title, no board › list), "
    + POOLINGS["mean"],
}
MARGIN = 16  # tokens: joins between prompt, header and chunk can tokenize a little differently


@dataclass(frozen=True)
class SubDoc:
    key: str  # "<kind>:<source_id>:<index>"
    card_id: str
    kind: str  # head | description | checklist | comment | attachment
    source_id: str
    index: int
    of: int  # chunks in this source
    start: int  # character span in the source text
    end: int
    header: str  # context line prepended to body chunks ("" for the head)
    text: str  # exactly what is embedded (before the model's prompt)
    tokens: int


def is_pooled(template: str) -> bool:
    return template.startswith("U-")


def parse(template: str) -> tuple[str, str]:
    """'U-mean' → ('mean', default chunker); 'U-head/md' → ('head', 'md')."""
    pooling, _, chunker = template[2:].partition("/")
    chunker = chunker or DEFAULT_CHUNKER
    if pooling not in POOLINGS or chunker not in CHUNKERS:
        raise ValueError(
            f"unknown sub-document template {template!r}: pooling one of {sorted(POOLINGS)}, "
            f"chunker one of {sorted(CHUNKERS)} (e.g. U-mean, U-head/md)"
        )
    return pooling, chunker


def unit_template(chunker: str) -> str:
    return f"U:{chunker}"


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def head_text(card: dict[str, Any], context: str = "location") -> str:
    title = (card.get("name") or "").strip()
    head = (
        title
        if context == "card"
        else f"{card.get('board') or ''} › {card.get('list') or ''} › {title}"
    )
    if card.get("labels"):
        head += "\nLabels: " + ", ".join(card["labels"])
    return head


def budget(profile: EmbeddingProfile, chunker: str, count: Callable[[str], int]) -> int:
    """Largest sub-document (header + chunk) in tokens, for every purpose's prompt."""
    limit = profile.context - max(count(profile.prompt(p)) for p in PURPOSES) - MARGIN
    size = CHUNKERS[chunker][0]
    return min(limit, size) if size else limit


def chunk_card(
    card: dict[str, Any],
    sources: list[tuple[str, str, str]],
    count: Callable[[str], int],
    limit: int,
    context: str = "location",
) -> list[SubDoc]:
    """Sub-documents of one card. `sources`: (kind, source_id, text) of its body.
    `context`: what the head and every body chunk's header say (see CHUNKERS)."""
    out: list[SubDoc] = []
    head = head_text(card, context)
    for i, span in enumerate(spans := chunking.split(head, count, limit)):
        out.append(
            SubDoc(
                f"head:{card['id']}:{i}",
                card["id"],
                "head",
                card["id"],
                i,
                len(spans),
                span.start,
                span.end,
                "",
                head[span.start : span.end],
                span.tokens,
            )
        )
    title = (card.get("name") or "").strip()
    header = (
        title
        if context == "card"
        else f"{card.get('board') or ''} › {card.get('list') or ''} › {title}"
    ) + "\n\n"
    room = limit - count(header)
    if room < 32:  # a pathological title: chunk the body without the context line
        header, room = "", limit
    for kind, source_id, text in sources:
        spans = chunking.split(text, count, room)
        for i, span in enumerate(spans):
            body = text[span.start : span.end]
            out.append(
                SubDoc(
                    f"{kind}:{source_id}:{i}",
                    card["id"],
                    kind,
                    source_id,
                    i,
                    len(spans),
                    span.start,
                    span.end,
                    header.strip(),
                    header + body,
                    count(header + body),
                )
            )
    return out


def build(
    conn: sqlite3.Connection,
    profile: EmbeddingProfile,
    cards: list[dict[str, Any]],
    chunker: str = DEFAULT_CHUNKER,
    progress: Callable[..., None] = lambda *_: None,
) -> dict[str, list[SubDoc]]:
    """{card_id: sub-documents} for a profile and chunker. Cards whose sources
    and context are unchanged since the last build are read back, not re-chunked."""
    sources: dict[str, list[tuple[str, str, str]]] = {c["id"]: [] for c in cards}
    for unit in iter_units(conn, list(sources), profile.data_dir):
        if unit.kind != "title":  # the head carries the title with its context
            sources[unit.card_id].append((unit.kind, unit.source_id, unit.text))
    size, context = CHUNKERS[chunker]
    # Location-context chunkers keep their original hash inputs, so existing caches stay valid.
    extra = [] if context == "location" else [context]
    wanted = {
        c["id"]: _hash(
            [
                head_text(c, context),
                sources[c["id"]],
                chunker,
                size,
                *extra,
                profile.context,
                [profile.prompt(p) for p in PURPOSES],
            ]
        )
        for c in cards
    }
    stored: dict[str, list[SubDoc]] = {}
    for row in conn.execute(
        f"SELECT * FROM units WHERE profile = ? AND chunker = ? AND card_id IN ({', '.join('?' * len(cards)) or 'NULL'})"
        " ORDER BY card_id, kind, source_id, idx",
        (profile.name, chunker, *wanted),
    ):
        if row["card_hash"] == wanted[row["card_id"]]:
            stored.setdefault(row["card_id"], []).append(
                SubDoc(
                    row["unit_key"],
                    row["card_id"],
                    row["kind"],
                    row["source_id"],
                    row["idx"],
                    row["of_n"],
                    row["char_start"],
                    row["char_end"],
                    row["header"],
                    row["text"],
                    row["tokens"],
                )
            )
    todo = [c for c in cards if c["id"] not in stored]
    if todo:
        cache: dict[str, int] = {}

        def count(text: str) -> int:
            if text not in cache:
                cache[text] = server.tokenize_count(profile, text) if text else 0
            return cache[text]

        limit = budget(profile, chunker, count)
        # Chunk everything first (tokenizing is slow: one HTTP call per new text),
        # then write in one short transaction, so no write lock is held while waiting.
        fresh: dict[str, list[SubDoc]] = {}
        for i, card in enumerate(todo, 1):
            fresh[card["id"]] = chunk_card(
                card, sources[card["id"]], count, limit, context
            )
            if i % 100 == 0 or i == len(todo):
                progress(
                    f"chunking {profile.name} {chunker}: {i}/{len(todo)} cards",
                    i,
                    len(todo),
                )
        now = utcnow()
        with conn:
            for card_id, subs in fresh.items():
                conn.execute(
                    "DELETE FROM units WHERE profile = ? AND chunker = ? AND card_id = ?",
                    (profile.name, chunker, card_id),
                )
                conn.executemany(
                    "INSERT INTO units (profile, chunker, unit_key, card_id, card_hash, kind, source_id, idx, of_n,"
                    " char_start, char_end, header, text, tokens, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            profile.name,
                            chunker,
                            s.key,
                            s.card_id,
                            wanted[s.card_id],
                            s.kind,
                            s.source_id,
                            s.index,
                            s.of,
                            s.start,
                            s.end,
                            s.header,
                            s.text,
                            s.tokens,
                            now,
                        )
                        for s in subs
                    ],
                )
        stored.update(fresh)
    return stored


def pool(
    pooling: str, subs: list[SubDoc], vectors: dict[str, np.ndarray]
) -> np.ndarray:
    """A card vector from its sub-document vectors (each unit-normalised first)."""
    unit = {
        s.key: vectors[s.key] / max(float(np.linalg.norm(vectors[s.key])), 1e-12)
        for s in subs
    }
    if pooling == "mean":
        v = np.mean([unit[s.key] for s in subs], axis=0)
    else:
        head = np.mean([unit[s.key] for s in subs if s.kind == "head"], axis=0)
        body = [unit[s.key] for s in subs if s.kind != "head"]
        if body:
            mean_body = np.mean(body, axis=0)
            v = 0.5 * head + 0.5 * mean_body / max(
                float(np.linalg.norm(mean_body)), 1e-12
            )
        else:
            v = head
    return (v / max(float(np.linalg.norm(v)), 1e-12)).astype(np.float32)


def _members_hash(template: str, subs: list[SubDoc]) -> str:
    return _hash([template, sorted((s.key, s.text) for s in subs)])


def embed_units(
    embedder: Any,
    cards: list[dict[str, Any]],
    chunker: str = DEFAULT_CHUNKER,
    purpose: str = "document",
) -> tuple[dict[str, int], dict[str, list[SubDoc]]]:
    """({unit_key: embeddings.id}, {card_id: sub-documents}), embedding only new
    or changed sub-documents. `embedder` is a vectors.Embedder."""
    conn, profile = embedder.conn, embedder.profile
    if not server.healthy(profile):
        _ = embedder.client  # starts the server (tokenizing needs it)
    subs_by_card = build(conn, profile, cards, chunker, embedder.progress)
    subs = [s for card_subs in subs_by_card.values() for s in card_subs]
    ids = embedder.embed_items(
        {s.key: s.text for s in subs},
        {s.key: s.card_id for s in subs},
        unit_template(chunker),
        purpose,
    )
    return ids, subs_by_card


# Retrieval over sub-documents (not a card vector, so not usable for clustering).
MAXP: dict[str, str] = {
    "U-max": f"sub-documents ({DEFAULT_CHUNKER}): each card scored by its best-matching sub-document (MaxP)",
}


def best_units(
    conn: sqlite3.Connection,
    vector: list[float],
    unit_ids: dict[str, int],
    subs_by_card: dict[str, list[SubDoc]],
    k: int,
    exclude: str | None = None,
) -> list[tuple[str, float, SubDoc]]:
    """MaxP: the top-k cards by their best-matching sub-document, with that sub-document."""
    from .vectors import nearest  # vectors imports this module

    by_key = {s.key: s for subs in subs_by_card.values() for s in subs}
    best: dict[str, tuple[float, SubDoc]] = {}
    for key, sim in nearest(conn, vector, unit_ids, len(unit_ids)):
        sub = by_key.get(key)
        if sub is None or sub.card_id == exclude or sub.card_id in best:
            continue
        best[sub.card_id] = (sim, sub)
        if len(best) >= k:
            break
    return [(card_id, sim, sub) for card_id, (sim, sub) in best.items()]


def matched_view(sub: SubDoc) -> dict[str, Any]:
    """What a hit shows about the sub-document that matched."""
    body = (
        sub.text[len(sub.header) :].strip()
        if sub.header and sub.text.startswith(sub.header)
        else sub.text
    )
    return {
        "key": sub.key,
        "kind": sub.kind,
        "index": sub.index,
        "of": sub.of,
        "start": sub.start,
        "end": sub.end,
        "tokens": sub.tokens,
        "text": body,
    }


def embed_pooled(
    embedder: Any, cards: list[dict[str, Any]], template: str, purpose: str
) -> dict[str, int]:
    """{card_id: embeddings.id} of pooled card vectors, embedding only new or
    changed sub-documents. `embedder` is a vectors.Embedder."""
    from .vectors import matrix  # vectors imports this module

    pooling, chunker = parse(template)
    conn, profile = embedder.conn, embedder.profile
    ids, subs_by_card = embed_units(embedder, cards, chunker, purpose)
    keys, data = matrix(conn, ids)
    vectors = dict(zip(keys, data))
    have = {
        r["item_key"]: (r["id"], r["source_hash"])
        for r in conn.execute(
            "SELECT id, item_key, source_hash FROM embeddings WHERE profile = ? AND template = ? AND purpose = ?",
            (profile.name, template, purpose),
        )
    }
    out: dict[str, int] = {}
    now = utcnow()
    for card_id, card_subs in subs_by_card.items():
        # Only sub-documents with a valid stored vector (one that stayed invalid after
        # recovery is left out and reported by the Embedder, never pooled as garbage).
        present = [s for s in card_subs if s.key in vectors]
        if not present:
            continue
        digest = _members_hash(template, present)
        if card_id in have and have[card_id][1] == digest:
            out[card_id] = have[card_id][0]
            continue
        vec = pool(pooling, present, vectors)
        cur = conn.execute(
            "INSERT OR REPLACE INTO embeddings (item_key, card_id, profile, template, purpose, source_hash,"
            " text_hash, prefix, dims, vector, call_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, NULL, ?)",
            (
                card_id,
                card_id,
                profile.name,
                template,
                purpose,
                digest,
                digest,
                len(vec),
                sqlite_vec.serialize_float32(vec.tolist()),
                now,
            ),
        )
        out[card_id] = int(cur.lastrowid or 0)
    conn.commit()
    return out


def verify(conn: sqlite3.Connection, tolerance: float = 1e-5) -> dict[str, Any]:
    """Recompute every pooled card vector from its stored sub-document vectors."""
    checked, mismatched, stale = 0, [], 0
    rows = conn.execute(
        "SELECT item_key, profile, template, purpose, source_hash, vector FROM embeddings"
        " WHERE call_id IS NULL AND template LIKE 'U-%'"
    ).fetchall()
    for row in rows:
        pooling, chunker = parse(row["template"])
        subs = [
            SubDoc(
                r["unit_key"],
                r["card_id"],
                r["kind"],
                r["source_id"],
                r["idx"],
                r["of_n"],
                r["char_start"],
                r["char_end"],
                r["header"],
                r["text"],
                r["tokens"],
            )
            for r in conn.execute(
                "SELECT * FROM units WHERE profile = ? AND chunker = ? AND card_id = ?"
                " ORDER BY kind, source_id, idx",
                (row["profile"], chunker, row["item_key"]),
            )
        ]
        if not subs or _members_hash(row["template"], subs) != row["source_hash"]:
            stale += 1
            continue
        vectors = {}
        for s in subs:
            got = conn.execute(
                "SELECT vector FROM embeddings WHERE profile = ? AND template = ? AND purpose = ?"
                " AND item_key = ? AND source_hash = ?",
                (
                    row["profile"],
                    unit_template(chunker),
                    row["purpose"],
                    s.key,
                    hashlib.sha256(s.text.encode()).hexdigest(),
                ),
            ).fetchone()
            if got is None:
                break
            vectors[s.key] = np.frombuffer(got[0], dtype=np.float32)
        if len(vectors) != len(subs):
            stale += 1
            continue
        checked += 1
        stored = np.frombuffer(row["vector"], dtype=np.float32)
        if float(np.max(np.abs(stored - pool(pooling, subs, vectors)))) > tolerance:
            mismatched.append(f"{row['profile']}/{row['template']}/{row['item_key']}")
    return {
        "checked": checked,
        "mismatched": len(mismatched),
        "stale": stale,
        "mismatched_items": mismatched[:20],
    }
