"""What the CLI and the web both offer about recorded model calls: check stored
vectors against them, send one again, and the reference side of a model.

Everything here returns data and reports progress through a callback; showing it
is up to `commands/models.py` and `web/routes/models.py`.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import chat
from .config import AppConfig, ConfigError
from .embedding import reference, server
from .embedding.profiles import EmbeddingProfile
from .embedding.profiles import from_config as embedding_profiles_from
from .models import (
    THINK_RE,
    ModelClient,
    ModelError,
    body_text,
    cosine,
    invalid_vectors,
)
from .plugins import cards as plugin_cards
from .plugins import vectors
from .plugins.units import iter_units, profile

Progress = Callable[..., None]


def quiet(*_: object) -> None:
    """Progress nobody watches."""


def known_ports(config: AppConfig, web_port: int = 8421) -> list[int]:
    """Ports this project's servers use: the web UI, every embedding profile, and
    the chat server we would start ourselves."""
    try:
        profiles = embedding_profiles_from(config)[1]
    except ConfigError:
        profiles = {}
    own_chat = config.models.server if config.models else None
    return [
        web_port,
        *(p.port for p in profiles.values()),
        *([own_chat.port] if own_chat else []),
    ]


# --- stored vectors against recorded responses ------------------------------------


def verify(conn: sqlite3.Connection, progress: Progress = quiet) -> dict[str, Any]:
    """Every stored vector against the response it came from."""
    [stored] = conn.execute("SELECT count(*) FROM embeddings").fetchone()
    progress(f"checking {stored} stored vectors against the recorded responses")
    return vectors.verify(conn)


def verified(report: dict[str, Any]) -> bool:
    return not (report["mismatched"] or report["pooled"]["mismatched"])


# --- replay -----------------------------------------------------------------------


def replay_kind(call: dict[str, Any] | sqlite3.Row, config: AppConfig) -> str | None:
    """How a recorded call can be sent again: "embedding", "chat", or None when the
    model it used is no longer configured (or it was not a request to a model)."""
    if call["url"].endswith("/embeddings"):
        profiles = embedding_profiles_from(config)[1]
        return "embedding" if call["model"] in profiles else None
    if call["url"].endswith("/chat/completions"):
        settings = chat.from_config(config)
        return "chat" if settings and settings.name == call["model"] else None
    return None


def replay(
    conn: sqlite3.Connection,
    config: AppConfig,
    call_id: int,
    *,
    env_file: Path = Path(".env"),
    batch: bool = True,
    split: bool = False,
    only: list[int] | None = None,
    progress: Progress = quiet,
) -> dict[str, Any]:
    """Send a recorded request again and put the old and the new result side by side.
    The model server is started if needed, after the memory guard. The replay is
    recorded like any other call, for the same cards.

    For embedding calls: `only` picks inputs (and their order), `split` also sends
    each input alone, and `batch=False` with `split` sends them only alone."""
    call = conn.execute(
        "SELECT url, model, request_body, response_body FROM model_calls WHERE id = ?",
        (call_id,),
    ).fetchone()
    if call is None:
        raise LookupError(f"no model call #{call_id}")
    kind = replay_kind(call, config)
    if kind is None:
        raise ModelError(
            f"call #{call_id} used {call['model']!r}, which is not a configured "
            "embedding profile or the configured chat model"
        )
    request = json.loads(body_text(call["request_body"]) or "null")
    try:
        response = json.loads(body_text(call["response_body"]) or "null")
    except json.JSONDecodeError:
        response = None  # the recorded answer was not JSON: nothing to compare with
    cards = [
        r[0]
        for r in conn.execute(
            "SELECT card_id FROM model_call_cards WHERE call_id = ?", (call_id,)
        )
    ]
    if kind == "chat":
        settings = chat.from_config(config, env_file)
        assert settings is not None  # replay_kind checked it
        return _replay_chat(conn, settings, call_id, request, response, cards, progress)
    selected = embedding_profiles_from(config)[1][call["model"]]
    return _replay_embedding(
        conn,
        selected,
        call_id,
        request["input"],
        response,
        cards,
        batch,
        split,
        only,
        progress,
    )


def _replay_chat(
    conn: sqlite3.Connection,
    settings: chat.ChatSettings,
    call_id: int,
    request: dict[str, Any],
    response: Any,
    cards: list[str],
    progress: Progress,
) -> dict[str, Any]:
    options = {
        k: v for k, v in request.items() if k not in ("model", "messages", "stream")
    }
    with chat.ChatSession(settings, conn, progress=progress) as session:
        new_id, answer = session.ask(
            request["messages"], cards, f"replay of #{call_id}", **options
        )
    try:
        old = response["choices"][0]["message"]["content"] or ""
    except KeyError, IndexError, TypeError:
        old = None
    return {
        "kind": "chat",
        "call": call_id,
        "new_call": new_id,
        "recorded": None if old is None else THINK_RE.sub("", old).strip(),
        "replayed": answer,
    }


def _side(vector: list[Any] | None) -> dict[str, Any] | None:
    """One vector in brief."""
    if vector is None:
        return None
    if invalid_vectors([vector]):
        return {"valid": False, "dims": len(vector or []), "norm": None, "head": []}
    return {
        "valid": True,
        "dims": len(vector),
        "norm": round(math.sqrt(sum(x * x for x in vector)), 6),
        "head": [round(x, 5) for x in vector[:4]],
    }


def _by_index(response: Any) -> dict[int, list[Any]]:
    """{input index: vector} of an embeddings response, {} when it holds none."""
    data = response.get("data") if isinstance(response, dict) else None
    return {r["index"]: r["embedding"] or [] for r in data or []}


def _replay_embedding(
    conn: sqlite3.Connection,
    selected: EmbeddingProfile,
    call_id: int,
    inputs: list[str] | str,
    response: Any,
    cards: list[str],
    batch: bool,
    split: bool,
    only: list[int] | None,
    progress: Progress,
) -> dict[str, Any]:
    recorded_inputs = [inputs] if isinstance(inputs, str) else inputs
    order = list(range(len(recorded_inputs))) if only is None else only
    if unknown := [i for i in order if not 0 <= i < len(recorded_inputs)]:
        raise ValueError(
            f"call #{call_id} has inputs 0 to {len(recorded_inputs) - 1}, not {unknown}"
        )
    texts = [recorded_inputs[i] for i in order]
    recorded = _by_index(response)
    if not server.healthy(selected):
        if selected.data_dir is None:
            raise ModelError(f"{selected.name}: no data dir to start its server from")
        progress(f"starting llama-server for {selected.name}")
        server.start(selected.data_dir, selected)
    client = ModelClient(selected.model_config(), conn)
    rows: list[dict[str, Any]] = [
        {
            "input": i,
            "tokens": server.tokenize_count(selected, text),
            "chars": len(text),
            "text": text[:60].replace("\n", " "),
            "recorded": _side(recorded.get(i)),
        }
        for i, text in zip(order, texts)
    ]
    out: dict[str, Any] = {
        "kind": "embedding",
        "call": call_id,
        "new_call": None,
        "model": selected.name,
        "context": selected.context,
        "tokens": sum(r["tokens"] for r in rows),
        "invalid": 0,
        "rows": rows,
    }

    # Which card each text came from, where the stored vectors still say so.
    card_of = {
        r["text_hash"]: r["card_id"]
        for r in conn.execute(
            "SELECT text_hash, card_id FROM embeddings WHERE call_id = ?", (call_id,)
        )
    }

    def cards_in(some: list[str]) -> list[str]:
        """The cards to link a request to: all of the call's if in doubt."""
        found = {card_of.get(vectors.text_hash(text)) for text in some}
        return cards if None in found else sorted(c for c in found if c)

    def send(some: list[str], purpose: str) -> tuple[int, dict[int, list[Any]]]:
        # Not client.embed: it refuses invalid vectors, and those are what we look for.
        new_id, data = client.request(
            "POST",
            "/embeddings",
            {"model": selected.name, "input": some},
            purpose,
            cards_in(some),
        )
        return new_id, _by_index(data)

    if batch:
        progress(f"sending the {len(texts)} inputs of call #{call_id} as one batch")
        out["new_call"], replayed = send(
            texts, f"replay of #{call_id} (batch of {len(texts)})"
        )
        for i, row in enumerate(rows):
            new, old = replayed.get(i, []), recorded.get(row["input"])
            row["replayed"] = _side(new)
            comparable = old is not None and not invalid_vectors([new, old])
            row["cosine"] = (
                round(cosine(new, old), 6) if comparable and old is not None else None
            )
            out["invalid"] += not row["replayed"]["valid"]
    if split or not batch:
        for i, (row, text) in enumerate(zip(rows, texts)):
            progress(f"sending input {row['input']} alone", i, len(texts))
            row["alone_call"], alone = send(
                [text], f"replay of #{call_id} input {row['input']} alone"
            )
            row["alone"] = _side(alone.get(0, []))
    return out


# --- a model's own config, and the text we would embed ------------------------------


def reference_config(model: str, trust_remote_code: bool = False) -> dict[str, Any]:
    """The model's own published config, read by its reference implementation in an
    isolated environment (the first use downloads it)."""
    result = reference.encode(model, [], trust_remote_code=trust_remote_code)
    return {k: v for k, v in vars(result).items() if k != "vectors"}


def text_lengths(
    conn: sqlite3.Connection,
    data_dir: Path,
    boards: list[str] | None = None,
    status: str = "open",
) -> dict[str, Any]:
    """Length profile, per kind of text, of what would be embedded for the cards."""
    ids = [c["id"] for c in plugin_cards.load(conn, boards=boards, status=status)]
    return {"cards": len(ids), "kinds": profile(list(iter_units(conn, ids, data_dir)))}
