"""Introspection over the Trello OpenAPI description in ./priv/."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

import httpx

DEFAULT_SPEC_GLOB = "priv/trello-api*.json"
PUBLISHED = "https://developer.atlassian.com/cloud/trello/swagger.v3.json"


def download(to: Path = Path("priv/trello-api.json")) -> Path:
    """Fetch the newest description; find_spec() prefers it to the included one."""
    response = httpx.get(PUBLISHED, timeout=60, follow_redirects=True)
    response.raise_for_status()
    if "paths" not in response.json():
        raise ValueError(f"{PUBLISHED} did not answer with an OpenAPI description")
    to.parent.mkdir(parents=True, exist_ok=True)
    to.write_bytes(response.content)
    load_spec.cache_clear()
    return to


def find_spec(explicit: Path | None = None) -> Path:
    if explicit:
        return explicit
    candidates = sorted(Path().glob(DEFAULT_SPEC_GLOB))
    if not candidates:
        raise FileNotFoundError(
            "no Trello API description here yet; get it with "
            "`treeeeeeeeeeeello spec download`"
        )
    return candidates[-1]


@cache
def load_spec(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def _deref(spec: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        section, name = node["$ref"].split("/")[-2:]
        node = spec["components"][section][name]
    return node


def paths(
    spec: dict[str, Any], contains: str | None = None, method: str = "get"
) -> list[dict[str, str]]:
    out = []
    for path, item in spec["paths"].items():
        if contains and contains.lower() not in path.lower():
            continue
        op = item.get(method)
        if op:
            out.append({"path": path, "summary": op.get("summary", "")})
    return out


def parameters(
    spec: dict[str, Any], path: str, method: str = "get"
) -> list[dict[str, str]]:
    item = spec["paths"].get(path)
    if item is None or method not in item:
        raise KeyError(f"no {method.upper()} {path} in spec")
    out = []
    for param in item[method].get("parameters", []) + item.get("parameters", []):
        param = _deref(spec, param)
        out.append(
            {
                "name": param.get("name", ""),
                "in": param.get("in", ""),
                "type": str((param.get("schema") or {}).get("type", "")),
                "description": " ".join((param.get("description") or "").split()),
            }
        )
    return out


def schema_names(spec: dict[str, Any]) -> list[str]:
    return sorted(spec["components"]["schemas"])


def schema_fields(spec: dict[str, Any], name: str) -> list[dict[str, str]]:
    schema = _deref(spec, spec["components"]["schemas"][name])
    out = []
    for field, prop in (schema.get("properties") or {}).items():
        prop = _deref(spec, prop) if "$ref" in prop else prop
        ref = prop.get("$ref") or (prop.get("items") or {}).get("$ref") or ""
        out.append(
            {
                "field": field,
                "type": str(prop.get("type", ""))
                + (f" → {ref.split('/')[-1]}" if ref else ""),
                "description": " ".join((prop.get("description") or "").split()),
            }
        )
    return out
