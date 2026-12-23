"""The web UI's routes, one module per area.

Each module has `register(app, web)`, which defines its routes on `app` using
the shared `web` context (see web/deps.py). To add an area, write the module
and list it in AREAS. Areas are registered in this order; it matters only for
two routes that can match the same request (the first one wins), so keep such
routes in one module.
"""

from __future__ import annotations

from . import (
    attachments,
    audit,
    backups,
    boards,
    bulk,
    cards,
    evaluation,
    explore,
    exports,
    history,
    jobs,
    live,
    models,
    ops,
    plugins,
    reports,
    search,
    similar,
    sources,
    spec,
    storage,
    sync,
    synthetic,
)

AREAS = (
    jobs,
    live,
    ops,
    storage,
    backups,
    plugins,
    sources,
    boards,
    synthetic,
    cards,
    bulk,
    similar,
    attachments,
    reports,
    audit,
    models,
    evaluation,
    sync,
    search,
    explore,
    history,
    exports,
    spec,
)
