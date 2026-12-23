"""The saved Trello OpenAPI snapshot, to read: endpoints, their parameters, schemas."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from ... import spec
from ..deps import Web


def register(app: FastAPI, web: Web) -> None:
    @app.get("/spec", response_class=HTMLResponse)
    def spec_page(request: Request, q: str = "", path: str = "", schema: str = ""):
        """The saved Trello API description."""
        try:
            doc = spec.load_spec(spec.find_spec())
        except (OSError, ValueError) as exc:
            return web.render(request, "spec.html", error=str(exc))
        names = spec.schema_names(doc)
        try:
            params = spec.parameters(doc, path) if path else []
        except KeyError as exc:
            raise HTTPException(404, str(exc.args[0])) from exc
        if schema and schema not in names:
            raise HTTPException(404, f"no schema {schema[:80]!r}")
        return web.render(
            request,
            "spec.html",
            error=None,
            q=q,
            path=path,
            params=params,
            schema=schema,
            fields_of=spec.schema_fields(doc, schema) if schema else [],
            paths=spec.paths(doc, q.strip() or None),
            names=names,
        )
