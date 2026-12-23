"""Does an embedding profile work? Checked, not assumed:

1. prompts   — the profile's prompts equal the model's own published config.
2. vectors   — llama.cpp output matches the reference implementation
               (sentence-transformers) on real card text, for query and
               document usage: minimum cosine ≥ threshold.
3. lengths   — how many real units exceed the model's context (those need
               chunking; they're reported, never silently truncated).
Every runtime request is recorded in model_calls.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from ..models import ModelClient
from ..plugins import cards as card_rows
from ..plugins.units import iter_units
from . import reference, server
from .profiles import EmbeddingProfile

# Reference prompt names for our purposes (sentence-transformers conventions).
REFERENCE_PROMPT_NAMES = {
    "query": ("query",),
    "document": ("document",),
    "clustering": ("Clustering", "clustering"),
}


def _cosines(a: list[list[float]], b: list[list[float]]) -> np.ndarray:
    x, y = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    y /= np.linalg.norm(y, axis=1, keepdims=True)
    return (x * y).sum(axis=1)


def _checks(
    out: dict[str, Any], mismatches: list[str], threshold: float
) -> list[dict[str, Any]]:
    """Each check on its own: ok is True or False, or None where it only informs."""
    over = out["units_over_context"]
    return [
        {
            "name": "prompts equal the published config",
            "ok": not mismatches,
            "detail": out["prompts"],
        },
        *(
            {
                "name": f"{p} vectors match the reference",
                "ok": out[f"{p}_min_cosine"] >= threshold,
                "detail": f"cosine at least {out[f'{p}_min_cosine']}, "
                f"mean {out[f'{p}_mean_cosine']} (needs {threshold})",
            }
            for p in ("query", "document")
        ),
        {
            "name": "text fits the context",
            "ok": None if over else True,
            "detail": f"longest {out['longest_unit_tokens']} of {out['context']} tokens"
            + (f"; {over} need sub-documents (a U- template)" if over else ""),
        },
    ]


def sample_units(
    read_conn: sqlite3.Connection, data_dir: Path, n: int
) -> tuple[list[str], list]:
    """A deterministic mix of real titles, descriptions and comments."""
    card_ids = [c["id"] for c in card_rows.load(read_conn, status="open")]
    units = sorted(
        iter_units(read_conn, card_ids, data_dir), key=lambda u: (u.kind, u.source_id)
    )
    titles = [u for u in units if u.kind == "title"]
    bodies = [u for u in units if u.kind in ("description", "comment")]
    picked = (
        titles[:: max(1, len(titles) // (n // 2))][: n // 2]
        + bodies[:: max(1, len(bodies) // (n - n // 2))]
    )
    return [u.text for u in picked[:n]], units


def audit_profile(
    store_conn: sqlite3.Connection,
    read_conn: sqlite3.Connection,
    data_dir: Path,
    profile: EmbeddingProfile,
    sample: int,
    threshold: float,
    progress: Callable[[str], None] = lambda _m: None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"profile": profile.name, "context": profile.context}

    # 1. prompts vs the model's published config
    progress(f"{profile.name}: reading published config ({profile.reference})")
    published = reference.encode(profile.reference, [])
    mismatches = []
    for purpose, prefix in profile.prompts.items():
        names = REFERENCE_PROMPT_NAMES.get(purpose, (purpose,))
        official = next(
            (published.prompts[n] for n in names if n in published.prompts), None
        )
        if official is not None and official != prefix:
            mismatches.append(f"{purpose}: config {prefix!r} ≠ published {official!r}")
    out["prompts"] = "match published" if not mismatches else "; ".join(mismatches)

    # 3. lengths, with the model's own tokenizer (only the longest candidates need counting)
    texts, units = sample_units(read_conn, data_dir, sample)
    if not units:
        raise ValueError("no open card has any text to compare with")
    longest = sorted(units, key=lambda u: len(u.text), reverse=True)[:40]
    counts = [
        (server.tokenize_count(profile, profile.prompt("document") + u.text), u)
        for u in longest
    ]
    out["longest_unit_tokens"] = max(c for c, _ in counts)
    out["units_over_context"] = sum(1 for c, _ in counts if c > profile.context)

    # 2. runtime vs reference, per purpose
    client = ModelClient(profile.model_config(), store_conn)
    fits = [
        t
        for t in texts
        if server.tokenize_count(profile, profile.prompt("document") + t)
        <= profile.context
    ]
    for purpose in ("query", "document"):
        prefix = profile.prompt(purpose)
        progress(
            f"{profile.name}: {purpose} vectors, llama.cpp vs reference ({len(fits)} texts)"
        )
        _, runtime = client.embed(
            [prefix + t for t in fits], [], f"embed audit {profile.name} {purpose}"
        )
        ref = reference.encode(profile.reference, fits, prompt=prefix).vectors
        cos = _cosines(runtime, ref)
        out[f"{purpose}_min_cosine"] = round(float(cos.min()), 5)
        out[f"{purpose}_mean_cosine"] = round(float(cos.mean()), 5)

    ok = not mismatches and all(
        out[f"{p}_min_cosine"] >= threshold for p in ("query", "document")
    )
    out["verdict"] = "PASS" if ok else "FAIL"
    out["checks"] = _checks(out, mismatches, threshold)
    out["reference_versions"] = published.versions
    return out
