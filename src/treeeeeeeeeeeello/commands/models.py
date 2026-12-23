"""The model endpoint: recorded calls, reference vectors, replay, verify."""

from __future__ import annotations

import json
from typing import Annotated

import httpx
import typer

from .. import model_tools, refs
from ..models import call_detail as model_call_detail
from ..models import calls as model_calls
from ..models import ModelError, body_text
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    console,
    emit,
    err,
    fail,
    open_readonly,
    state,
)

models_app = typer.Typer(
    no_args_is_help=True,
    help="Model endpoint: check it, and inspect every recorded request and response.",
)


@models_app.command("calls")
def models_calls(
    run: Annotated[
        int | None, typer.Option(help="Only calls made by this plugin run.")
    ] = None,
    card: Annotated[
        str | None,
        typer.Option(help=f"Only calls that included this card: {REF_HELP}."),
    ] = None,
    limit: int = 50,
    as_json: JsonOpt = False,
) -> None:
    """Recorded model calls, newest first. `models call ID` shows one in full."""
    conn = open_readonly()
    card_id = refs.resolve_one(conn, "card", card) if card else None
    emit(
        model_calls(conn, run, card_id, limit),
        as_json,
        title="Model calls",
        columns=(
            "id",
            "at",
            "run_id",
            "purpose",
            "model",
            "status",
            "error",
            "duration_ms",
            "prompt_tokens",
            "completion_tokens",
            "cards",
            "request_bytes",
            "response_bytes",
        ),
    )


@models_app.command("call")
def models_call(call_id: int, as_json: JsonOpt = False) -> None:
    """One model call exactly as sent and received: URL, headers, request body, response body."""
    try:
        detail = model_call_detail(open_readonly(), call_id)
    except LookupError as exc:
        fail(str(exc))
        return
    for key in ("request_body", "response_body"):
        detail[key] = body_text(detail[key])
    if as_json:
        emit(detail, True)
        return
    for key in ("request_body", "response_body"):
        try:
            detail[key] = json.dumps(
                json.loads(detail[key] or "null"), indent=2, ensure_ascii=False
            )
        except json.JSONDecodeError:
            pass
    meta = {
        k: v
        for k, v in detail.items()
        if k not in ("request_body", "response_body", "cards")
    }
    emit(meta, False, title=f"Model call #{call_id}")
    if detail["cards"]:
        emit(detail["cards"], False, title="Cards included")
    console.rule("request body (exactly as sent)")
    print(detail["request_body"])
    console.rule("response body (exactly as received)")
    print(detail["response_body"])


@models_app.command("reference")
def models_reference(
    model: Annotated[
        str,
        typer.Argument(
            help="Hugging Face repo of the reference model, e.g. Qwen/Qwen3-Embedding-0.6B."
        ),
    ],
    trust_remote_code: Annotated[
        bool, typer.Option(help="Required by some models' own code (e.g. nomic).")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """The model's own published config via its reference implementation (isolated, pinned env)."""
    from ..embedding import reference

    try:
        info = model_tools.reference_config(model, trust_remote_code)
    except reference.ReferenceError as exc:
        fail(str(exc))
        return
    emit(info, as_json, title=f"Reference config: {model}")


@models_app.command("profile-text")
def models_profile_text(
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | closed-board | all")
    ] = "open",
    as_json: JsonOpt = False,
) -> None:
    """Length profile of what would be embedded: titles, descriptions, comments, attachments."""
    report = model_tools.text_lengths(
        open_readonly(), state.config().data_dir, board, status_
    )
    emit(
        report["kinds"],
        as_json,
        title=f"Text units in {report['cards']} cards (characters / whitespace words)",
    )


@models_app.command("replay")
def models_replay(
    call_id: Annotated[int, typer.Argument(help="A recorded call (`models calls`).")],
    split: Annotated[
        bool,
        typer.Option(
            help="Also send each input on its own, to see if the batch matters."
        ),
    ] = False,
    batch: Annotated[
        bool,
        typer.Option(
            help="Send the whole batch (--no-batch with --split: inputs one by one only, in order)."
        ),
    ] = True,
    only: Annotated[
        str | None,
        typer.Option(help="Only these input indices, in this order (e.g. 11,0,10)."),
    ] = None,
    compare: Annotated[
        bool,
        typer.Option(
            help="Cosine of each replayed vector to the originally recorded one."
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Resend a recorded request exactly as it was sent. For an embedding call: which
    inputs come back invalid (null/NaN). For a chat call: the old and the new answer.
    Replays are recorded like any other call."""
    try:
        order = [int(i) for i in only.split(",")] if only else None
        with Store(state.config().db_path) as store:
            result = model_tools.replay(
                store.conn,
                state.config(),
                call_id,
                env_file=state.env_file,
                batch=batch,
                split=split,
                only=order,
                progress=lambda m, *_: err.print(f"  {m}"),
            )
    except (ModelError, LookupError, ValueError, httpx.HTTPError) as exc:
        fail(str(exc))
        return
    if result["kind"] == "chat":
        emit(
            {k: result[k] for k in ("recorded", "replayed")},
            as_json,
            title=f"Replay of #{call_id} as call #{result['new_call']}",
        )
        return

    def verdict(side: dict) -> str:
        return "ok" if side["valid"] else "INVALID"

    rows = []
    for r in result["rows"]:
        row = {k: r[k] for k in ("input", "tokens", "chars", "text")}
        if batch and compare:
            row["cosine_to_recorded"] = r["cosine"]
        if batch:
            row["batch"] = verdict(r["replayed"])
        if "alone" in r:
            row |= {"alone": verdict(r["alone"]), "call": r["alone_call"]}
        rows.append(row)
    title = (
        f"Replay of #{call_id}: {len(rows)} inputs, {result['tokens']} tokens, "
        f"context {result['context']}"
    )
    if batch:
        title += f"; batch replayed as call #{result['new_call']}: {result['invalid']} invalid"
    emit(rows, as_json, title=title)


@models_app.command("verify")
def models_verify(as_json: JsonOpt = False) -> None:
    """Audit every stored embedding against the verbatim response recorded in model_calls."""
    with Store(state.config().db_path) as store:
        report = model_tools.verify(store.conn)
    emit(report, as_json, title="Embedding index audit")
    if not model_tools.verified(report):
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    app.add_typer(models_app, name="models")
