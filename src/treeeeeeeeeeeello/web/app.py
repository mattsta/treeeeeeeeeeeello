"""FastAPI app: server-rendered pages and HTMX partials over the local store.

Reads come from the mirror + local patches (eff_* views); every write goes
through LocalLayer into the append-only local_ops log. Nothing here can reach
Trello except the explicit, read-only "Sync now" action.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import attachments, highlight, markdown, query, refs
from ..config import AppConfig
from ..embedding.profiles import default_profile
from ..embedding.profiles import from_config as embedding_profiles_from
from ..local import LocalError, LocalLayer
from ..models import ModelError
from ..models import calls as model_calls
from ..plugins import evaluation, explore, sweep
from ..plugins import runner as plugin_runner
from ..plugins import semantic
from ..plugins import synthetic as plugin_synthetic
from ..plugins.base import PluginError
from ..plugins.vectors import ALL_TEMPLATES, DEFAULT_TEMPLATE
from ..store import SchemaOutdated, Store, connect, ensure_schema
from . import runner, timefmt, views
from .sync_runner import SyncRunner

HERE = Path(__file__).parent
LABEL_COLORS = {
    "green", "yellow", "orange", "red", "purple", "blue", "sky", "lime", "pink", "black",
}


KIND_ICONS = {"markdown": "📝", "image": "🖼", "pdf": "📄", "text": "⌨", "binary": "📦"}


def kind_icon(kind: str) -> str:
    return KIND_ICONS.get(kind, "📦")


def label_class(color: str | None) -> str:
    base = (color or "").split("_")[0]
    return f"lbl-{base}" if base in LABEL_COLORS else "lbl-none"


@dataclass
class Ctx:
    conn: sqlite3.Connection
    layer: LocalLayer


def get_ctx(request: Request) -> Iterator[Ctx]:
    """Per-request connection (no DDL) plus the local edit layer. In read-only
    mode the connection itself is opened read-only, so SQLite refuses writes."""
    state = request.app.state
    conn = connect(state.config.db_path, check_same_thread=False, read_only=state.read_only)
    try:
        yield Ctx(conn, LocalLayer(conn, actor="web", init_schema=False))
    finally:
        conn.close()


DB = Annotated[Ctx, Depends(get_ctx)]

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
READ_ONLY_DETAIL = "read-only mode: this server does not change anything (restart without --read-only to edit)"


def create_app(config: AppConfig, env_file: Path = Path(".env"), read_only: bool = False) -> FastAPI:
    if not config.db_path.exists():
        raise FileNotFoundError(f"no local store at {config.db_path}; run `treeeeeeeeeeeello fetch-all` first")
    if read_only:
        # Never write, not even schema DDL: an outdated or never-opened store is refused.
        ensure_schema(config.db_path, allow_upgrade=False)
        probe = connect(config.db_path, read_only=True)
        try:
            if not probe.execute("SELECT 1 FROM sqlite_master WHERE name = 'eff_cards'").fetchone():
                raise SchemaOutdated("local edit layer not initialized; start once without --read-only")
        finally:
            probe.close()
    else:
        # Schema setup happens once here; request connections skip DDL.
        with Store(config.db_path) as store:
            LocalLayer(store.conn)
            plugin_synthetic.seed_starters(store.conn)  # only if none exist yet

    app = FastAPI(title="treeeeeeeeeeeello", docs_url="/api/docs", redoc_url=None)
    app.state.config = config
    app.state.read_only = read_only

    @app.middleware("http")
    async def read_only_lock(request: Request, call_next):
        """Server-side lock: in read-only mode no mutating request reaches a route."""
        if read_only and request.method not in SAFE_METHODS:
            return JSONResponse({"detail": READ_ONLY_DETAIL}, status_code=403)
        return await call_next(request)

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(label_class=label_class, pretty=views.pretty, kind_icon=kind_icon,
                                 read_only=read_only)
    templates.env.filters["md"] = lambda text: Markup(markdown.render(text))
    templates.env.filters["ts"] = timefmt.ago  # exact timestamp + live "(… ago)"
    templates.env.filters["trello_md"] = lambda text: Markup(markdown.render(text, trello=True))
    syncer = SyncRunner(config, env_file)

    def render(request: Request, template: str, /, status_code: int = 200, headers: dict[str, str] | None = None,
               **context: Any) -> HTMLResponse:
        """Positional-only template name, so templates may use any context key (e.g. `name`)."""
        return templates.TemplateResponse(request, template, context, status_code=status_code, headers=headers)

    def is_htmx(request: Request) -> bool:
        return request.headers.get("hx-request") == "true"

    def card_update(request: Request, ctx: Ctx, card_id: str, relayout: bool = False) -> HTMLResponse:
        """Re-rendered panel plus the board tile swapped out-of-band. `relayout`
        also re-fetches the columns (the card changed list or visibility)."""
        return render(
            request, "_card_update.html",
            card=views.card_panel(ctx.conn, ctx.layer, card_id),
            tile=views.card_tile(ctx.conn, card_id),
            headers={"HX-Trigger": "localChanged, boardChanged" if relayout else "localChanged"},
        )

    def guard(fn):  # map domain errors to HTTP errors
        try:
            return fn()
        except (LookupError, LocalError) as exc:
            raise HTTPException(404 if isinstance(exc, LookupError) else 400, str(exc)) from exc

    # --- pages -----------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, ctx: DB):
        return render(request, "index.html", workspaces=views.workspaces_with_boards(ctx.conn),
                      synthetic=plugin_synthetic.definitions(ctx.conn), sync=syncer.status)

    # --- synthetic workspaces (derived, read-only placements) ---------------------------

    def synthetic_editor(request: Request, name: str, text: str, error: str | None = None, is_new: bool = False,
                         status_code: int = 200) -> HTMLResponse:
        return render(request, "synthetic_edit.html", name=name, text=text, error=error, is_new=is_new,
                      plugins=list(plugin_runner.registry().values()), status_code=status_code)

    @app.get("/synthetic/new", response_class=HTMLResponse)
    def synthetic_new(request: Request):
        return synthetic_editor(request, "", plugin_synthetic.EXAMPLE, is_new=True)

    @app.get("/s/{name}/edit", response_class=HTMLResponse)
    def synthetic_edit(request: Request, ctx: DB, name: str):
        known = {d["name"]: d for d in plugin_synthetic.definitions(ctx.conn)}
        if name not in known:
            raise HTTPException(404, f"no synthetic workspace {name!r}")
        return synthetic_editor(request, name, known[name]["toml"])

    @app.post("/synthetic", response_class=HTMLResponse)
    def synthetic_save(request: Request, ctx: DB, name: Annotated[str, Form()], text: Annotated[str, Form()],
                       is_new: Annotated[bool, Form()] = False):
        """Validate and store a definition; errors re-render the editor inline."""
        name = name.strip()
        if not name:
            return synthetic_editor(request, name, text, "Give the workspace a name.", is_new)
        try:
            plugin_synthetic.define(ctx.conn, name, text)
        except PluginError as exc:
            return synthetic_editor(request, name, text, str(exc), is_new)
        return Response(status_code=204, headers={"HX-Redirect": f"/s/{quote(name)}"})

    @app.get("/s/{name}", response_class=HTMLResponse)
    def synthetic_board(request: Request, ctx: DB, name: str):
        """Opening a synthetic board rebuilds it first if its definition or the
        boards changed since the last build (lazy; read-only mode never writes)."""
        known = {d["name"]: d for d in plugin_synthetic.definitions(ctx.conn)}
        if name not in known:
            raise HTTPException(404, f"no synthetic workspace {name!r}")
        try:
            verdict = (plugin_synthetic.freshness(ctx.conn, name) if read_only
                       else plugin_synthetic.ensure_built(ctx.conn, name, embedding=default_profile(config)))
        except (PluginError, ModelError, ValueError) as exc:
            verdict = {"stale": True, "why": f"build failed: {exc}"}
        build, columns = views.synthetic_columns(ctx.conn, name)
        return render(request, "synthetic.html", definition=known[name], build=build, columns=columns,
                      verdict=verdict)

    @app.post("/s/{name}/build")
    def synthetic_rebuild(ctx: DB, name: str):
        try:
            plugin_synthetic.build(ctx.conn, name, embedding=default_profile(config))
        except (PluginError, ModelError, LookupError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/b/{board_id}", response_class=HTMLResponse)
    def board(request: Request, ctx: DB, board_id: str, q: str = "", label: str = "", member: str = "",
              status: str = "open"):
        filters = views.BoardFilters(q, label, member, status)
        header = guard(lambda: views.board_header(ctx.conn, board_id))
        return render(request, "board.html", board=header, filters=filters,
                      columns=views.board_columns(ctx.conn, board_id, filters))

    @app.get("/b/{board_id}/columns", response_class=HTMLResponse)
    def board_columns(request: Request, ctx: DB, board_id: str, q: str = "", label: str = "", member: str = "",
                      status: str = "open"):
        filters = views.BoardFilters(q, label, member, status)
        url = f"/b/{board_id}" + (f"?{filters.as_query()}" if filters.active else "")
        return render(request, "_columns.html", board={"id": board_id}, filters=filters,
                      columns=views.board_columns(ctx.conn, board_id, filters), headers={"HX-Replace-Url": url})

    @app.get("/c/{card_id}", response_class=HTMLResponse)
    def card(request: Request, ctx: DB, card_id: str):
        detail = guard(lambda: views.card_panel(ctx.conn, ctx.layer, card_id))
        return render(request, "_card_panel.html" if is_htmx(request) else "card.html", card=detail)

    # --- attachments (local files only) -----------------------------------------------

    @app.get("/a/{attachment_id}", response_class=HTMLResponse)
    def attachment_viewer(request: Request, ctx: DB, attachment_id: str):
        view = guard(lambda: views.attachment_view(ctx.conn, config.data_dir, attachment_id))
        return render(request, "_viewer.html" if is_htmx(request) else "viewer.html", v=view)

    @app.get("/a/{attachment_id}/raw")
    def attachment_raw(ctx: DB, attachment_id: str):
        att = guard(lambda: attachments.get(ctx.conn, attachment_id))
        try:
            path = attachments.local_file(config.data_dir, att)
        except (FileNotFoundError, PermissionError) as exc:
            raise HTTPException(404, str(exc)) from exc
        media_type, sandboxed = attachments.serve_type(att)
        headers = {
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(att.name)}",
            "X-Content-Type-Options": "nosniff",
        }
        if sandboxed:
            headers["Content-Security-Policy"] = "sandbox"
        return FileResponse(path, media_type=media_type, headers=headers)

    @app.get("/a/{attachment_id}/run", response_class=HTMLResponse)
    def attachment_run(request: Request, ctx: DB, attachment_id: str):
        """Sandboxed live preview of a .tsx/.jsx attachment (see web/runner.py)."""
        att = guard(lambda: attachments.get(ctx.conn, attachment_id))
        if att.ext not in runner.RUNNABLE_EXTS:
            raise HTTPException(400, f"{att.name} is not a runnable .tsx/.jsx file")
        try:
            source = attachments.read_text(attachments.local_file(config.data_dir, att))
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        return render(
            request, "runner.html", file_name=att.name, source=source, import_map=runner.import_map(),
            cdn=runner.module_cdn_prefix(), external=runner.external_query(),
            sucrase_url=runner.sucrase_url(), tailwind_url=runner.tailwind_url(),
            headers={"Content-Security-Policy": runner.content_security_policy(),
                     "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"},
        )

    @app.get("/assets/highlight.css")
    def highlight_css():
        return Response(highlight.stylesheet(), media_type="text/css",
                        headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request, ctx: DB):
        return render(request, "audit.html", **views.audit(ctx.conn, ctx.layer))

    # --- observability: model calls, plugin runs, embedding profiles --------------------

    @app.get("/models", response_class=HTMLResponse)
    def model_calls_page(request: Request, ctx: DB, run: int | None = None, card: str | None = None,
                         limit: int = 200):
        card_id = guard(lambda: refs.resolve_one(ctx.conn, "card", card)) if card else None
        return render(request, "model_calls.html", calls=model_calls(ctx.conn, run, card_id, limit),
                      run=run, card=card, profiles=views.embedding_profiles_view(config))

    @app.get("/models/{call_id}", response_class=HTMLResponse)
    def model_call_page(request: Request, ctx: DB, call_id: int):
        return render(request, "model_call.html", c=guard(lambda: views.model_call_view(ctx.conn, call_id)))

    # --- retrieval evaluation (pooled, blind judging) ------------------------------------

    @app.get("/eval", response_class=HTMLResponse)
    def eval_home(request: Request, ctx: DB):
        run = evaluation.latest_run(ctx.conn)
        return render(request, "eval.html", run=run, queries=evaluation.queries(ctx.conn),
                      metrics=evaluation.metrics(ctx.conn, run["id"]) if run else [],
                      coverage=json.loads(run["coverage"] or "{}") if run else {})

    @app.get("/eval/{query_id}", response_class=HTMLResponse)
    def eval_query(request: Request, ctx: DB, query_id: int):
        run = evaluation.latest_run(ctx.conn)
        q = next((q for q in evaluation.queries(ctx.conn) if q["id"] == query_id), None)
        if run is None or q is None:
            raise HTTPException(404, "no eval run or unknown query")
        return render(request, "eval_query.html", run=run, q=q, pool=evaluation.pool(ctx.conn, run["id"], query_id),
                      strategies=json.loads(run["strategies"]), queries=evaluation.queries(ctx.conn))

    @app.post("/eval/{query_id}/judge", response_class=HTMLResponse)
    def eval_judge(request: Request, ctx: DB, query_id: int, card_id: Annotated[str, Form()],
                   grade: Annotated[int, Form()]):
        guard(lambda: evaluation.judge(ctx.conn, query_id, card_id, grade))
        return render(request, "_eval_grade.html", query_id=query_id, card_id=card_id, grade=grade)

    @app.post("/eval/queries", response_class=HTMLResponse)
    def eval_add_query(ctx: DB, text: Annotated[str, Form()]):
        if text.strip():
            evaluation.add_query(ctx.conn, text)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/c/{card_id}/models", response_class=HTMLResponse)
    def card_models(request: Request, ctx: DB, card_id: str):
        return render(request, "_card_models.html", m=views.card_models_view(ctx.conn, card_id))

    @app.get("/runs", response_class=HTMLResponse)
    def plugin_runs_page(request: Request, ctx: DB, build: int | None = None):
        return render(request, "plugin_runs.html", runs=views.plugin_runs_view(ctx.conn, build), build=build)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def plugin_run_page(request: Request, ctx: DB, run_id: int):
        return render(request, "plugin_run.html", r=guard(lambda: views.plugin_run_view(ctx.conn, run_id)))

    # --- local edits -------------------------------------------------------------------

    @app.post("/c/{card_id}/edit", response_class=HTMLResponse)
    def edit_card(request: Request, ctx: DB, card_id: str, name: Annotated[str, Form()],
                  description: Annotated[str, Form()] = ""):
        current = guard(lambda: ctx.layer.card(card_id))
        changed = {k: v for k, v in (("name", name.strip()), ("description", description))
                   if v != (current[k] or "")}
        if changed:
            guard(lambda: ctx.layer.update("card", card_id, **changed))
        return card_update(request, ctx, card_id)

    @app.post("/c/{card_id}/archive", response_class=HTMLResponse)
    def archive_card(request: Request, ctx: DB, card_id: str):
        current = guard(lambda: ctx.layer.card(card_id))
        ctx.layer.update("card", card_id, closed=0 if current["closed"] else 1)
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/c/{card_id}/move-to", response_class=HTMLResponse)
    def move_card_to_list(request: Request, ctx: DB, card_id: str, list_id: Annotated[str, Form()]):
        """Panel move: to the bottom of another list."""
        current = guard(lambda: ctx.layer.card(card_id))
        if list_id != current["list_id"]:
            last = ctx.conn.execute(
                "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0 ORDER BY pos DESC LIMIT 1", (list_id,)
            ).fetchone()
            guard(lambda: ctx.layer.move_card(card_id, list_id, last[0] if last else None, None))
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/c/{card_id}/move")
    def move_card(ctx: DB, card_id: str, list_id: Annotated[str, Form()],
                  prev_id: Annotated[str, Form()] = "", next_id: Annotated[str, Form()] = ""):
        guard(lambda: ctx.layer.move_card(card_id, list_id, prev_id or None, next_id or None))
        return Response(status_code=204, headers={"HX-Trigger": "localChanged"})

    @app.post("/c/{card_id}/note", response_class=HTMLResponse)
    def add_note(request: Request, ctx: DB, card_id: str, text: Annotated[str, Form()]):
        if text.strip():
            guard(lambda: ctx.layer.add_note(card_id, text))
        return card_update(request, ctx, card_id)

    @app.post("/c/{card_id}/reset", response_class=HTMLResponse)
    def reset_card(request: Request, ctx: DB, card_id: str):
        guard(lambda: ctx.layer.reset("card", card_id))
        if card_id.startswith("local-"):  # a reset local card no longer exists
            return HTMLResponse("", headers={"HX-Trigger": "localChanged, boardChanged, closePanel"})
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/check/{item_id}/toggle", response_class=HTMLResponse)
    def toggle_check(request: Request, ctx: DB, item_id: str):
        guard(lambda: ctx.layer.toggle_check_item(item_id))
        card_id = ctx.conn.execute("SELECT card_id FROM check_items WHERE id = ?", (item_id,)).fetchone()[0]
        return card_update(request, ctx, card_id)

    @app.post("/l/{list_id}/cards", response_class=HTMLResponse)
    def create_card(request: Request, ctx: DB, list_id: str, name: Annotated[str, Form()]):
        if not name.strip():
            return Response(status_code=204)
        card_id = guard(lambda: ctx.layer.create_card(list_id, name))
        return render(request, "_card_tile.html", card=views.card_tile(ctx.conn, card_id),
                      headers={"HX-Trigger": "localChanged"})

    @app.post("/ops/{op_id}/revert", response_class=HTMLResponse)
    def revert_op(request: Request, ctx: DB, op_id: int):
        guard(lambda: ctx.layer.revert(op_id))
        return render(request, "_audit_local.html", **views.audit(ctx.conn, ctx.layer),
                      headers={"HX-Trigger": "localChanged"})

    @app.get("/local/badge", response_class=HTMLResponse)
    def local_badge(request: Request, ctx: DB):
        count = ctx.conn.execute("SELECT count(*) FROM local_patches").fetchone()[0]
        return render(request, "_local_badge.html", count=count)

    # --- sync --------------------------------------------------------------------------------

    @app.post("/sync", response_class=HTMLResponse)
    def start_sync(request: Request, full: Annotated[bool, Form()] = False):
        syncer.start(full=full)
        return render(request, "_sync_status.html", sync=syncer.status)

    @app.get("/sync/status", response_class=HTMLResponse)
    def sync_status(request: Request):
        # 286 tells htmx to stop polling once the sync has finished.
        code = 200 if syncer.status.running else 286
        return render(request, "_sync_status.html", sync=syncer.status, status_code=code,
                      headers=None if syncer.status.running else {"HX-Trigger": "syncFinished"})

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    def location(ctx: Ctx, kind: str, object_id: str) -> str:
        """Where a ref lands: cards open in their board with the panel deep-linked."""
        if kind == "card":
            board_id = ctx.conn.execute("SELECT board_id FROM eff_cards WHERE id = ?", (object_id,)).fetchone()[0]
            return f"/b/{board_id}#card={object_id}"
        return f"/b/{object_id}"

    @app.get("/r/{ref}")
    def resolve_ref(ctx: DB, ref: str):
        """Jump to a board or card by any ref form (shortLink, URL, name, id suffix)."""
        for kind in ("card", "board"):
            try:
                return RedirectResponse(location(ctx, kind, refs.resolve_one(ctx.conn, kind, ref)), status_code=303)
            except LookupError:
                continue
        raise HTTPException(404, f"nothing matches {ref!r}")

    @app.get("/search", response_class=HTMLResponse)
    def search(request: Request, ctx: DB, q: str = ""):
        """Global search: an exact ref jumps straight there; anything else lists matches."""
        found = query.search(ctx.conn, q)
        if found["exact"] and not any(found[k] for k in ("attachments", "comments")) and len(found["cards"]) <= 1:
            return RedirectResponse(location(ctx, found["exact"]["kind"], found["exact"]["id"]), status_code=303)
        return render(request, "search.html", s=found, templates_=ALL_TEMPLATES)

    def all_profiles() -> list:
        return list(embedding_profiles_from(config)[1].values())

    @app.get("/search/semantic", response_class=HTMLResponse)
    def search_semantic(request: Request, ctx: DB, q: str, template: str = DEFAULT_TEMPLATE):
        """Semantic results from every embedding profile, side by side (lazy-loaded)."""
        if read_only:
            return render(request, "_semantic_results.html", r=None, q=q, reason=(
                "Semantic search is off in read-only mode: every model call is recorded, which needs writes."))
        if template not in ALL_TEMPLATES:
            raise HTTPException(400, f"unknown template {template!r}")
        result = semantic.search(ctx.conn, all_profiles(), q, template)
        return render(request, "_semantic_results.html", r=result, q=q, reason=None)

    # --- cluster explorer ------------------------------------------------------------------

    @app.get("/explore", response_class=HTMLResponse)
    def explore_page(request: Request, ctx: DB):
        boards = query.rows(ctx.conn, "SELECT id, name FROM boards WHERE deleted = 0 AND closed = 0 ORDER BY name")
        return render(request, "explore.html", profiles=[p.name for p in all_profiles()],
                      default=getattr(default_profile(config), "name", None), boards=boards, templates_=ALL_TEMPLATES)

    def explore_params(request: Request) -> dict[str, Any]:
        q = request.query_params
        try:
            return {"template": q.get("template", "U-mean"), "boards": q.getlist("board") or None,
                    "method": q.get("method", "hdbscan"), "min_cluster_size": int(q.get("min_cluster_size", 15)),
                    "min_samples": int(q["min_samples"]) if q.get("min_samples") else None,
                    "selection": q.get("selection", "eom"), "epsilon": float(q.get("epsilon") or 0),
                    "dims": int(q.get("dims", 16)), "reducer": q.get("reducer", "umap"), "k": int(q.get("k", 8))}
        except ValueError as exc:
            raise HTTPException(400, f"bad clustering parameter: {exc}") from exc

    @app.get("/explore/data.json")
    def explore_data(request: Request, ctx: DB, profile: str, projection: str = "pca"):
        chosen = embedding_profiles_from(config)[1].get(profile)
        if chosen is None:
            raise HTTPException(404, f"no embedding profile {profile!r}")
        try:
            data = explore.explore(ctx.conn, chosen, projection=projection, can_embed=not read_only,
                                   **explore_params(request))
        except (ModelError, ValueError, LookupError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data)

    @app.get("/explore/compare.json")
    def explore_compare(request: Request, ctx: DB):
        try:
            data = explore.compare(ctx.conn, all_profiles(), can_embed=not read_only, **explore_params(request))
        except (ModelError, ValueError, LookupError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data)

    @app.get("/explore/sweeps.json")
    def explore_sweeps(ctx: DB, template: str | None = None):
        """Recorded parameter sweeps (`cluster sweep`), newest per profile × template × scope."""
        return JSONResponse(sweep.latest(ctx.conn, template))

    @app.get("/c/{card_id}/similar", response_class=HTMLResponse)
    def card_similar(request: Request, ctx: DB, card_id: str, template: str = DEFAULT_TEMPLATE):
        if read_only:
            return render(request, "_semantic_results.html", r=None, q=None, reason=(
                "Similar cards are off in read-only mode: every model call is recorded, which needs writes."))
        result = guard(lambda: semantic.similar_to(ctx.conn, all_profiles(), card_id, template))
        return render(request, "_semantic_results.html", r=result, q=None, reason=None, compact=True)

    return app
