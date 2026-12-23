"""Models: recorded calls and plugin runs, the embedding models and the chat model
(state, start, stop, test), stored vectors against recorded responses, and replays.

What the buttons do is in model_tools.py, embedding/tools.py, chat.py and the
operations registry; here it only becomes jobs and pages.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from ... import chat, model_tools, operations, refs
from ...embedding import tools
from ...jobs import JobContext
from ...models import calls as model_calls
from ...plugins import vectors
from .. import views
from ..deps import DB, Ctx, Web, guard, utcnow_minus

RESULTS_KEPT = 100  # latest results remembered (one per kind of check, one per replay)
# The operator actions this page offers; all of them are on /ops as well.
ACTION_GROUPS = ("embedding servers", "chat model")


def register(app: FastAPI, web: Web) -> None:
    # The latest result of each check, by key: {"at", "job", "result"}. Kept until the
    # server stops, so a page shows it after the job itself has been forgotten.
    latest: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def launch(
        request: Request,
        kind: str,
        key: str,
        title: str,
        work: Callable[[JobContext], Any],
        params: dict[str, Any] | None = None,
    ) -> HTMLResponse:
        """Run `work` as a job, remember its result under `key`, and reload the page
        when it is done. Pressing again while it runs, with the same `params`, joins
        the running job."""

        def run(jc: JobContext) -> None:  # no job result: pressing later runs it again
            result = work(jc)
            latest[key] = {"at": utcnow_minus(0), "job": jc.job.id, "result": result}
            latest.move_to_end(key)
            while len(latest) > RESULTS_KEPT:
                latest.popitem(last=False)

        job = web.jobs.submit(kind, f"models|{key}|{params or ''}", title, run, params)
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=True,
        )

    def shown(key: str) -> dict[str, Any]:
        """What a page shows for one check: its latest result, and the job when it is
        still going or has failed since."""
        job = next(
            (j for j in web.jobs.recent(500) if j.key.startswith(f"models|{key}|")),
            None,
        )
        unfinished = job is not None and job.status in ("queued", "running", "failed")
        return {
            "latest": latest.get(key),
            "job": job.view() if job and unfinished else None,
            "ahead": web.jobs.ahead_of(job) if job else 0,
        }

    # --- recorded calls ---------------------------------------------------------------

    @app.get("/models", response_class=HTMLResponse)
    def model_calls_page(
        request: Request,
        ctx: DB,
        run: int | None = None,
        card: str | None = None,
        limit: int = 200,
    ):
        """Every recorded model call."""
        card_id = (
            guard(lambda: refs.resolve_one(ctx.conn, "card", card)) if card else None
        )
        return web.render(
            request,
            "model_calls.html",
            calls=model_calls(ctx.conn, run, card_id, limit),
            run=run,
            card=card,
            profiles=views.embedding_profiles_view(web.config),
            verify=shown("verify"),
        )

    @app.post("/models/verify", response_class=HTMLResponse)
    def verify_vectors(request: Request):
        """Check every stored vector against the recorded responses, as a job."""
        return launch(
            request,
            "verify",
            "verify",
            "check stored vectors against recorded responses",
            lambda jc: model_tools.verify(jc.conn, jc.progress),
        )

    # --- embedding models and the chat model (before /models/{call_id}) ----------------

    @app.get("/models/embeddings", response_class=HTMLResponse)
    def embedding_models_page(request: Request):
        """Embedding models, their coverage and audits, the chat model, and memory."""
        return web.render(
            request,
            "embedding_models.html",
            profiles=tools.status(web.config),
            templates_=vectors.ALL_TEMPLATES,
            default_template=vectors.DEFAULT_TEMPLATE,
            purposes=tools.EMBED_PURPOSES,
            servers=shown("server"),
            embed=shown("embed"),
            audit=shown("audit"),
            lengths=shown("lengths"),
            reference=shown("reference"),
            chat_test=shown("chat-test"),
        )

    @app.get("/models/embeddings/coverage", response_class=HTMLResponse)
    def embedding_coverage(request: Request, ctx: DB):
        """How many cards have current vectors (a job: it reads every card's text)."""
        vectors_seen = ctx.conn.execute(
            "SELECT (SELECT max(id) FROM embeddings), (SELECT count(*) FROM embeddings),"
            " (SELECT max(rowid) FROM units)"
        ).fetchone()
        job = web.jobs.submit(
            "coverage",
            f"coverage|{web.snapshot(ctx.conn)}|{tuple(vectors_seen)}",
            "count cards with current vectors",
            lambda jc: {
                "rows": tools.coverage(
                    jc.conn, web.all_profiles(), progress=jc.progress
                )
            },
        )
        return web.job_partial(request, job, "_embedding_coverage.html")

    @app.get("/models/chat", response_class=HTMLResponse)
    def chat_model(request: Request):
        """The chat model and the memory guard. Its own fragment, because it asks the
        configured server for its model names (at most chat.STATUS_TIMEOUT_S)."""
        return web.render(
            request, "_chat_status.html", c=chat.status(web.config, web.env_file)
        )

    @app.post("/models/actions/{name}", response_class=HTMLResponse)
    def model_action(request: Request, name: str):
        """Start or stop an embedding server, or test the chat model: an operator
        action, run from here so that this page shows its result."""
        ctx = operations.OperationContext(web.config, web.env_file)
        operation = guard(lambda: operations.get(ctx, name))
        if operation.group not in ACTION_GROUPS:
            raise HTTPException(404, f"{name!r} is not an action of this page")
        return launch(
            request,
            "ops",
            "chat-test" if operation.group == "chat model" else "server",
            operation.title,
            lambda jc: operation.run(ctx, jc.progress),
            {"action": name},
        )

    def one_profile(name: str):
        found = web.profiles_by_name().get(name)
        if found is None:
            raise HTTPException(404, f"no embedding profile {name!r}")
        return found

    @app.post("/models/embeddings/embed", response_class=HTMLResponse)
    def embed_missing(
        request: Request,
        ctx: DB,
        profile: Annotated[str, Form()],
        template: Annotated[str, Form()] = vectors.DEFAULT_TEMPLATE,
        purpose: Annotated[str, Form()] = "document",
        board: Annotated[str, Form()] = "",
    ):
        """Embed the open cards whose current text has no vector yet."""
        chosen = one_profile(profile)
        if template not in vectors.ALL_TEMPLATES or purpose not in tools.EMBED_PURPOSES:
            raise HTTPException(
                400, f"unknown template or purpose {template}/{purpose}"
            )
        boards = [board.strip()] if board.strip() else None
        if boards:
            guard(lambda: refs.resolve_many(ctx.conn, "board", boards[0]))
        return launch(
            request,
            "embed",
            "embed",
            f"embed cards with {profile} · {template}/{purpose}"
            + (f" · board {board.strip()}" if boards else ""),
            lambda jc: tools.embed_cards(
                jc.conn,
                chosen,
                template,
                purpose,
                boards=boards,
                skip_long=True,  # reported with the result; the other cards still count
                progress=jc.progress,
            ),
            {
                "profile": profile,
                "template": template,
                "purpose": purpose,
                "board": board.strip(),
            },
        )

    @app.post("/models/embeddings/audit", response_class=HTMLResponse)
    def audit_profiles(
        request: Request,
        profile: Annotated[str, Form()] = "",
        sample: Annotated[int, Form(ge=2, le=500)] = 24,
        threshold: Annotated[float, Form(gt=0, le=1)] = 0.99,
    ):
        """Check a model's prompts and vectors against its reference, as a job."""
        chosen = [one_profile(profile)] if profile else web.all_profiles()
        return launch(
            request,
            "embed",
            "audit",
            f"audit embedding models: {', '.join(p.name for p in chosen)}",
            lambda jc: tools.audit(
                jc.conn,
                jc.conn,
                web.config.data_dir,
                chosen,
                sample,
                threshold,
                jc.progress,
            ),
            {"profile": profile, "sample": sample, "threshold": threshold},
        )

    @app.post("/models/embeddings/lengths", response_class=HTMLResponse)
    def text_lengths(request: Request):
        """How many real texts exceed each model's context, as a job."""
        return launch(
            request,
            "lengths",
            "lengths",
            "measure the text that would be embedded",
            lambda jc: model_tools.text_lengths(jc.conn, web.config.data_dir),
        )

    @app.post("/models/embeddings/reference", response_class=HTMLResponse)
    def reference_config(request: Request, profile: Annotated[str, Form()]):
        """The published config of a configured profile's reference model."""
        repo = one_profile(profile).reference

        def work(jc: JobContext) -> dict[str, Any]:
            jc.progress(f"reading {repo} (the first time downloads it)")
            return model_tools.reference_config(repo)

        return launch(
            request,
            "embed",
            "reference",
            f"published config of {repo}",
            work,
            {"repo": repo},
        )

    # --- one recorded call --------------------------------------------------------------

    @app.get("/models/{call_id}", response_class=HTMLResponse)
    def model_call_page(request: Request, ctx: DB, call_id: int):
        """One model call exactly as sent and received."""
        call = guard(lambda: views.model_call_view(ctx.conn, call_id))
        return web.render(
            request,
            "model_call.html",
            c=call,
            replay_kind=model_tools.replay_kind(call, web.config),
            replay=shown(f"replay|{call_id}"),
        )

    @app.post("/models/{call_id}/replay", response_class=HTMLResponse)
    def replay_call(
        request: Request,
        ctx: DB,
        call_id: int,
        split: Annotated[bool, Form()] = False,
    ):
        """Send the call again (its server is started if needed, after the memory guard)."""
        if not ctx.conn.execute(
            "SELECT 1 FROM model_calls WHERE id = ?", (call_id,)
        ).fetchone():
            raise HTTPException(404, f"no model call #{call_id}")
        return launch(
            request,
            "embed",
            f"replay|{call_id}",
            f"replay model call #{call_id}",
            lambda jc: model_tools.replay(
                jc.conn,
                web.config,
                call_id,
                env_file=web.env_file,
                split=split,
                progress=jc.progress,
            ),
            {"call": call_id, "split": split},
        )

    # --- what models saw of a card ------------------------------------------------------

    @app.get("/c/{card_id}/models", response_class=HTMLResponse)
    def card_models(request: Request, ctx: DB, card_id: str):
        """What models saw of one card, for the card panel."""
        return web.render(
            request,
            "_card_models.html",
            m=views.card_models_view(ctx.conn, card_id),
            card_id=card_id,
        )

    @app.get("/c/{card_id}/embedding-text", response_class=HTMLResponse)
    def card_embedding_text(
        request: Request,
        ctx: DB,
        card_id: str,
        profile: str = "",
        purpose: str = "document",
    ):
        """Exactly what one model is sent for a card: each template and each
        sub-document, with the model's own prompt in front."""
        texts = guard(lambda: tools.card_templates(ctx.conn, card_id))
        profiles = web.all_profiles()
        if purpose not in tools.EMBED_PURPOSES:
            raise HTTPException(400, f"unknown purpose {purpose!r}")
        chosen = one_profile(profile) if profile else next(iter(profiles), None)
        return web.render(
            request,
            "card_embedding_text.html",
            card=card_name(ctx, card_id),
            card_id=card_id,
            profiles=[p.name for p in profiles],
            profile=chosen.name if chosen else "",
            purpose=purpose,
            purposes=tools.EMBED_PURPOSES,
            prompt=chosen.prompt(purpose) if chosen else "",
            texts=texts,
            units=tools.card_units(ctx.conn, card_id, chosen.name if chosen else None),
        )

    def card_name(ctx: Ctx, card_id: str) -> str:
        return ctx.conn.execute(
            "SELECT name FROM eff_cards WHERE id = ?", (card_id,)
        ).fetchone()[0]

    # --- plugin runs --------------------------------------------------------------------

    @app.get("/runs", response_class=HTMLResponse)
    def plugin_runs_page(request: Request, ctx: DB, build: int | None = None):
        """Every plugin run."""
        return web.render(
            request,
            "plugin_runs.html",
            runs=views.plugin_runs_view(ctx.conn, build),
            build=build,
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def plugin_run_page(request: Request, ctx: DB, run_id: int):
        """One plugin run: parameters, the data it saw, results per card, its model calls."""
        return web.render(
            request,
            "plugin_run.html",
            r=guard(lambda: views.plugin_run_view(ctx.conn, run_id)),
        )
