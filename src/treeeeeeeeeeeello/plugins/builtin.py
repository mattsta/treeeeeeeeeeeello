"""Built-in plugins: simple, deterministic, and fully explained per card."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from ..timespan import days as span_days
from .base import Card, PluginContext, Result
from .cards import parse_ts


@dataclass
class TextSelector:
    name: str = "text"
    version: str = "1"
    kind: str = "selector"
    description: str = "Cards whose name or description contains any (or all) of the given terms, or a regex."

    def params_schema(self) -> dict[str, Any]:
        return {
            "properties": {
                "any": {
                    "type": "array",
                    "default": [],
                    "description": "match if any term appears",
                },
                "all": {
                    "type": "array",
                    "default": [],
                    "description": "match only if every term appears",
                },
                "regex": {
                    "type": "string",
                    "default": "",
                    "description": "Python regex (case-insensitive)",
                },
                "fields": {"type": "array", "default": ["name", "description"]},
            }
        }

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]:
        any_terms = [t.lower() for t in params["any"]]
        all_terms = [t.lower() for t in params["all"]]
        pattern = (
            re.compile(params["regex"], re.IGNORECASE) if params["regex"] else None
        )
        if not (any_terms or all_terms or pattern):
            raise ValueError("text: give at least one of any / all / regex")
        out = []
        for card in ctx.cards:
            text = " ".join(str(card.get(f) or "") for f in params["fields"]).lower()
            hits = [t for t in any_terms if t in text]
            if any_terms and not hits:
                continue
            if all_terms and not all(t in text for t in all_terms):
                continue
            match = pattern.search(text) if pattern else None
            if pattern and not match:
                continue
            why = hits or all_terms or ([match.group(0)] if match else [])
            out.append(
                Result(card["id"], 1.0, "text: " + ", ".join(f"'{w}'" for w in why))
            )
        return out


@dataclass
class StaleSelector:
    name: str = "stale"
    version: str = "1"
    kind: str = "selector"
    description: str = "Cards with no activity for at least `days` days."

    def params_schema(self) -> dict[str, Any]:
        return {"properties": {"days": {"type": "integer", "default": 30}}}

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]:
        out = []
        for card in ctx.cards:
            last = parse_ts(card["date_last_activity"]) or parse_ts(card["created_at"])
            if last is None:
                continue
            idle = (ctx.as_of - last).days
            if idle >= params["days"]:
                out.append(
                    Result(
                        card["id"],
                        1.0,
                        f"stale: idle {span_days(idle * 86400)}",
                        {"idle_days": idle},
                    )
                )
        return out


@dataclass
class LabelSelector:
    name: str = "label"
    version: str = "1"
    kind: str = "selector"
    description: str = (
        "Cards carrying any of the given labels (name or color, case-insensitive)."
    )

    def params_schema(self) -> dict[str, Any]:
        return {
            "properties": {"any": {"type": "array", "default": []}},
            "required": ["any"],
        }

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]:
        wanted = {w.lower() for w in params["any"]}
        out = []
        for card in ctx.cards:
            hits = [
                label for label in card["labels"] if label and label.lower() in wanted
            ]
            if hits:
                out.append(Result(card["id"], 1.0, "label: " + ", ".join(hits)))
        return out


@dataclass
class HasSelector:
    name: str = "has"
    version: str = "1"
    kind: str = "selector"
    description: str = "Cards that have any of: attachments, comments, checklist, open_checklist, due, description."

    FEATURES: ClassVar[dict[str, Callable[[Card], bool]]] = {
        "attachments": lambda c: (c["attachments"] or 0) > 0,
        "comments": lambda c: (c["comments"] or 0) > 0,
        "checklist": lambda c: (c["check_total"] or 0) > 0,
        "open_checklist": lambda c: (c["check_total"] or 0) > (c["check_done"] or 0),
        "due": lambda c: bool(c["due"]) and not c["due_complete"],
        "description": lambda c: bool((c["description"] or "").strip()),
    }

    def params_schema(self) -> dict[str, Any]:
        return {
            "properties": {
                "any": {
                    "type": "array",
                    "default": [],
                    "description": ", ".join(self.FEATURES),
                }
            },
            "required": ["any"],
        }

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]:
        unknown = set(params["any"]) - set(self.FEATURES)
        if unknown:
            raise ValueError(
                f"has: unknown features {sorted(unknown)}; use {sorted(self.FEATURES)}"
            )
        out = []
        for card in ctx.cards:
            hits = [f for f in params["any"] if self.FEATURES[f](card)]
            if hits:
                out.append(Result(card["id"], 1.0, "has: " + ", ".join(hits)))
        return out


@dataclass
class PriorityV1:
    """score = Σ weightᵢ · componentᵢ, every component in [0, 1]:

    due       overdue → 1; due within `horizon_days` → linear 1..0; else 0
    activity  recency of last activity, half-life `half_life_days`
    progress  started-but-unfinished checklist → 1 − done/total (0 if none/complete)
    discussion  comment count, saturating: 1 − e^(−comments/5)
    """

    name: str = "priority.v1"
    version: str = "1"
    kind: str = "scorer"
    description: str = "Weighted, explained priority from due pressure, recency, checklist progress, discussion."

    def params_schema(self) -> dict[str, Any]:
        return {
            "properties": {
                "weights": {
                    "type": "object",
                    "default": {
                        "due": 3.0,
                        "activity": 1.0,
                        "progress": 1.0,
                        "discussion": 0.5,
                    },
                },
                "horizon_days": {"type": "number", "default": 14},
                "half_life_days": {"type": "number", "default": 30},
            }
        }

    def run(self, ctx: PluginContext, params: dict[str, Any]) -> list[Result]:
        weights = {
            "due": 0.0,
            "activity": 0.0,
            "progress": 0.0,
            "discussion": 0.0,
            **params["weights"],
        }
        unknown = set(weights) - {"due", "activity", "progress", "discussion"}
        if unknown:
            raise ValueError(f"priority.v1: unknown weights {sorted(unknown)}")
        out = []
        for card in ctx.cards:
            parts = {
                "due": self._due(card, ctx, params["horizon_days"]),
                "activity": self._activity(card, ctx, params["half_life_days"]),
                "progress": self._progress(card),
                "discussion": 1 - math.exp(-(card["comments"] or 0) / 5),
            }
            contrib = {k: weights[k] * v for k, v in parts.items()}
            score = round(sum(contrib.values()), 3)
            top = [
                f"{k} {v:.2f}"
                for k, v in sorted(contrib.items(), key=lambda kv: -kv[1])
                if v >= 0.01
            ]
            out.append(
                Result(
                    card["id"],
                    score,
                    f"priority {score:.2f}" + (f" ({', '.join(top)})" if top else ""),
                    {"components": parts, "weights": weights},
                )
            )
        return out

    @staticmethod
    def _due(card: dict, ctx: PluginContext, horizon: float) -> float:
        due = parse_ts(card["due"])
        if due is None or card["due_complete"]:
            return 0.0
        days = (due - ctx.as_of).total_seconds() / 86400
        if days <= 0:
            return 1.0
        return max(0.0, 1 - days / horizon)

    @staticmethod
    def _activity(card: dict, ctx: PluginContext, half_life: float) -> float:
        last = parse_ts(card["date_last_activity"]) or parse_ts(card["created_at"])
        if last is None:
            return 0.0
        age = max(0.0, (ctx.as_of - last).total_seconds() / 86400)
        return 0.5 ** (age / half_life)

    @staticmethod
    def _progress(card: dict) -> float:
        total, done = card["check_total"] or 0, card["check_done"] or 0
        if total == 0 or done in (0, total):
            return 0.0
        return 1 - done / total


BUILTINS = [
    TextSelector(),
    StaleSelector(),
    LabelSelector(),
    HasSelector(),
    PriorityV1(),
]
