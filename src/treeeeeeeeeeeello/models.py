"""Client for an OpenAI-compatible model endpoint, with total transparency.

Every request is recorded in `model_calls` *before* its result is used: the
URL, the headers (Authorization redacted), the exact JSON body sent, the exact
response text received, status, latency, and token usage, linked to the
plugin run and to every card whose content was included. There is no code
path that talks to a model without writing that record.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import ModelConfig, load_env
from .store import body_text, pack_body, utcnow

REDACTED = "[redacted]"
THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def invalid_vectors(vectors: list[Any]) -> list[int]:
    """Indices of vectors that are empty or hold anything but finite numbers (llama.cpp
    returns null for NaN components; storing those would corrupt the index)."""
    return [
        i
        for i, v in enumerate(vectors)
        if not v
        or any(
            not isinstance(x, (int, float))
            or isinstance(x, bool)
            or not math.isfinite(x)
            for x in v
        )
    ]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


class ModelError(RuntimeError):
    """`failed_request`: the request itself failed (`status` None: no answer at all),
    as opposed to an answer we could not use."""

    def __init__(
        self,
        message: str,
        call_id: int | None = None,
        *,
        status: int | None = None,
        failed_request: bool = False,
    ):
        super().__init__(message + (f" (model call #{call_id})" if call_id else ""))
        self.call_id = call_id
        self.status = status
        self.failed_request = failed_request


class InvalidVectors(ModelError):
    """The model answered, but some vectors hold null/NaN/infinite values. The
    response stays in model_calls; the vectors must never be stored."""

    def __init__(self, message: str, call_id: int | None, indices: list[int]):
        super().__init__(message, call_id)
        self.indices = indices


def auth_headers(
    config: ModelConfig, env_file: Path
) -> tuple[dict[str, str], dict[str, str]]:
    """(headers to send, headers to record: the key redacted)."""
    headers = {"Content-Type": "application/json"}
    key = None
    if config.api_key_file:
        try:
            lines = config.api_key_file.read_text().splitlines()
        except OSError as exc:
            raise ModelError(f"can't read [models] api_key_file: {exc}") from exc
        key = next((s for x in lines if (s := x.strip()) and s[0] != "#"), None)
        if not key:
            raise ModelError(f"{config.api_key_file} holds no API key")
    elif config.api_key_env:
        key = load_env(env_file, config.api_key_env).get(config.api_key_env)
        if not key:
            raise ModelError(
                f"{config.api_key_env} is not set (environment or {env_file})"
            )
    if key:
        headers["Authorization"] = f"Bearer {key}"
    recorded = {
        k: (REDACTED if k.lower() == "authorization" else v) for k, v in headers.items()
    }
    return headers, recorded


@dataclass
class ModelClient:
    config: ModelConfig
    conn: sqlite3.Connection
    run_id: int | None = None
    env_file: Path = Path(".env")
    transport: httpx.BaseTransport | None = None

    def _url(self, path: str) -> str:
        return self.config.base_url.rstrip("/") + path

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        purpose: str,
        card_ids: Iterable[str] = (),
    ) -> tuple[int, Any]:
        """Send one request and record it verbatim. Returns (call_id, parsed JSON)."""
        url = self._url(path)
        headers, recorded_headers = auth_headers(self.config, self.env_file)
        sent = json.dumps(body, ensure_ascii=False) if body is not None else ""
        started = time.perf_counter()
        status, response_text, error = None, None, None
        try:
            with httpx.Client(
                timeout=self.config.timeout_s, transport=self.transport
            ) as http:
                response = http.request(
                    method, url, headers=headers, content=sent.encode() or None
                )
            status, response_text = response.status_code, response.text
            if response.status_code >= 400:
                error = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            error = f"{type(exc).__name__}: {exc}"
        duration = (time.perf_counter() - started) * 1000

        parsed: Any = None
        if response_text:
            try:
                parsed = json.loads(response_text)
            except json.JSONDecodeError:
                error = error or "response was not JSON"
        usage = (parsed or {}).get("usage", {}) if isinstance(parsed, dict) else {}
        cur = self.conn.execute(
            "INSERT INTO model_calls (run_id, at, purpose, method, url, model, request_headers, request_body,"
            " status, response_body, error, duration_ms, prompt_tokens, completion_tokens,"
            " request_bytes, response_bytes)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.run_id,
                utcnow(),
                purpose,
                method,
                url,
                (body or {}).get("model"),
                json.dumps(recorded_headers),
                pack_body(sent),
                status,
                pack_body(response_text),
                error,
                round(duration, 1),
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                len(sent.encode()),
                None if response_text is None else len(response_text.encode()),
            ),
        )
        call_id = int(cur.lastrowid or 0)
        self.conn.executemany(
            "INSERT OR IGNORE INTO model_call_cards (call_id, card_id) VALUES (?, ?)",
            [(call_id, c) for c in card_ids],
        )
        self.conn.commit()
        if error:
            raise ModelError(
                f"{purpose}: {error}"
                + (f": {response_text[:300]}" if response_text else ""),
                call_id,
                status=status,
                failed_request=True,
            )
        return call_id, parsed

    # --- typed calls ------------------------------------------------------------------

    def list_models(self) -> list[str]:
        _, data = self.request("GET", "/models", None, "list models")
        return [m.get("id", "?") for m in (data or {}).get("data", [])]

    def embed(
        self, texts: list[str], card_ids: list[str], purpose: str
    ) -> tuple[int, list[list[float]]]:
        if not self.config.embed_model:
            raise ModelError("no embed_model configured under [models]")
        call_id, data = self.request(
            "POST",
            "/embeddings",
            {"model": self.config.embed_model, "input": texts},
            purpose,
            card_ids,
        )
        vectors = [
            row["embedding"] for row in sorted(data["data"], key=lambda r: r["index"])
        ]
        if len(vectors) != len(texts):
            raise ModelError(
                f"{purpose}: expected {len(texts)} vectors, got {len(vectors)}", call_id
            )
        bad = invalid_vectors(vectors)
        if bad:
            raise InvalidVectors(
                f"{purpose}: the model returned invalid vectors (null, NaN or infinite values) for "
                f"input(s) {bad} of {len(texts)}; they were not stored. The exact request and "
                f"response: `models call {call_id}`; re-send it with `models replay {call_id}`.",
                call_id,
                bad,
            )
        return call_id, vectors

    def chat(
        self,
        messages: list[dict[str, str]],
        card_ids: list[str],
        purpose: str,
        **options: Any,
    ) -> tuple[int, str]:
        if not self.config.chat_model:
            raise ModelError("no chat_model configured under [models]")
        body = {
            "model": self.config.chat_model,
            "messages": messages,
            "stream": False,
            **options,
        }
        call_id, data = self.request(
            "POST", "/chat/completions", body, purpose, card_ids
        )
        try:
            content = data["choices"][0]["message"]["content"] or ""
        except KeyError, IndexError, TypeError:
            raise ModelError(f"{purpose}: unexpected response shape", call_id) from None
        # Reasoning models wrap thoughts in <think>…</think>; callers get the answer.
        # The raw response (thoughts included) stays in model_calls.
        return call_id, THINK_RE.sub("", content).strip()


def calls(
    conn: sqlite3.Connection,
    run_id: int | None = None,
    card_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    where, params = [], []
    if run_id is not None:
        where.append("m.run_id = ?")
        params.append(run_id)
    if card_id is not None:
        where.append("m.id IN (SELECT call_id FROM model_call_cards WHERE card_id = ?)")
        params.append(card_id)
    sql = (
        "SELECT m.id, m.at, m.run_id, m.purpose, m.model, m.method, m.url, m.status, m.error, m.duration_ms,"
        " m.prompt_tokens, m.completion_tokens,"
        " coalesce(m.request_bytes, octet_length(m.request_body)) AS request_bytes,"
        " coalesce(m.response_bytes, octet_length(m.response_body)) AS response_bytes,"
        " (SELECT count(*) FROM model_call_cards c WHERE c.call_id = m.id) AS cards"
        " FROM model_calls m"
        + (f" WHERE {' AND '.join(where)}" if where else "")
        + " ORDER BY m.id DESC LIMIT ?"
    )
    return [dict(r) for r in conn.execute(sql, [*params, limit])]


def call_detail(conn: sqlite3.Connection, call_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM model_calls WHERE id = ?", (call_id,)).fetchone()
    if row is None:
        raise LookupError(f"no model call {call_id}")
    detail = dict(row)
    for body in ("request", "response"):
        text = detail[f"{body}_body"] = body_text(detail[f"{body}_body"])
        detail[f"{body}_bytes"] = None if text is None else len(text.encode())
    detail["cards"] = [
        dict(r)
        for r in conn.execute(
            "SELECT c.card_id, e.short_link AS ref, e.name FROM model_call_cards c"
            " LEFT JOIN eff_cards e ON e.id = c.card_id WHERE c.call_id = ?",
            (call_id,),
        )
    ]
    return detail
