"""The model endpoint: recorded calls, reference vectors, replay, verify."""

from __future__ import annotations

import json
from typing import Annotated

import typer

from .. import refs
from ..models import call_detail as model_call_detail
from ..models import calls as model_calls
from ..plugins import cards as plugin_cards
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    console,
    embedding_profiles,
    emit,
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
        result = reference.encode(model, [], trust_remote_code=trust_remote_code)
    except reference.ReferenceError as exc:
        fail(str(exc))
        return
    info = {k: v for k, v in vars(result).items() if k != "vectors"}
    emit(info, as_json, title=f"Reference config: {model}")


@models_app.command("profile-text")
def models_profile_text(
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | all")
    ] = "open",
    as_json: JsonOpt = False,
) -> None:
    """Length profile of what would be embedded: titles, descriptions, comments, attachments."""
    from ..plugins.units import iter_units, profile

    conn = open_readonly()
    card_ids = [c["id"] for c in plugin_cards.load(conn, boards=board, status=status_)]
    units = list(iter_units(conn, card_ids, state.config().data_dir))
    emit(
        profile(units),
        as_json,
        title=f"Text units in {len(card_ids)} cards (characters / whitespace words)",
    )


@models_app.command("replay")
def models_replay(
    call_id: Annotated[
        int, typer.Argument(help="A recorded embedding call (`models calls`).")
    ],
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
    """Resend a recorded embedding request exactly as it was sent; report which inputs
    come back invalid (null/NaN). Replays are recorded like any other call."""
    from ..embedding import server
    from ..models import ModelClient, cosine, invalid_vectors

    with Store(state.config().db_path) as store:
        row = store.conn.execute(
            "SELECT model, request_body, response_body FROM model_calls WHERE id = ?",
            (call_id,),
        ).fetchone()
        if row is None:
            fail(f"no model call #{call_id}")
            return
        inputs = json.loads(row["request_body"])["input"]
        order = [int(i) for i in only.split(",")] if only else list(range(len(inputs)))
        inputs = [inputs[i] for i in order]
        profile = next(
            (p for p in embedding_profiles(None) if p.name == row["model"]), None
        )
        if profile is None:
            fail(
                f"call #{call_id} used {row['model']!r}, which is not a configured embedding profile"
            )
            return
        if not server.healthy(profile):
            server.start(profile.data_dir, profile)
        client = ModelClient(profile.model_config(), store.conn)

        tokens = [server.tokenize_count(profile, t) for t in inputs]
        rows = [
            {
                "input": order[i],
                "tokens": tokens[i],
                "chars": len(t),
                "text": t[:60].replace("\n", " "),
            }
            for i, t in enumerate(inputs)
        ]
        title = f"Replay of #{call_id}: {len(inputs)} inputs, {sum(tokens)} tokens, context {profile.context}"
        if batch:  # exactly as sent; validation bypassed to see what came back
            new_id, data = client.request(
                "POST",
                "/embeddings",
                {"model": profile.name, "input": inputs},
                f"replay of #{call_id} (batch of {len(inputs)})",
                [],
            )
            replayed = [
                r["embedding"] for r in sorted(data["data"], key=lambda r: r["index"])
            ]
            bad = set(invalid_vectors(replayed))
            if compare:
                recorded = {
                    r["index"]: r["embedding"]
                    for r in json.loads(row["response_body"])["data"]
                }
                for i, vec in enumerate(replayed):
                    old = recorded.get(order[i])
                    rows[i]["cosine_to_recorded"] = (
                        None
                        if i in bad or old is None or invalid_vectors([old])
                        else round(cosine(vec, old), 6)
                    )
            for i, row in enumerate(rows):
                row["batch"] = "INVALID" if i in bad else "ok"
            title += f"; batch replayed as call #{new_id}: {len(bad)} invalid"
        if split or not batch:
            for i, text in enumerate(inputs):
                one_id, one = client.request(
                    "POST",
                    "/embeddings",
                    {"model": profile.name, "input": [text]},
                    f"replay of #{call_id} input {i} alone",
                    [],
                )
                rows[i]["alone"] = (
                    "INVALID"
                    if invalid_vectors([one["data"][0]["embedding"]])
                    else "ok"
                )
                rows[i]["call"] = one_id
    emit(rows, as_json, title=title)


@models_app.command("verify")
def models_verify(as_json: JsonOpt = False) -> None:
    """Audit every stored embedding against the verbatim response recorded in model_calls."""
    from ..plugins.vectors import verify

    with Store(state.config().db_path) as store:
        report = verify(store.conn)
    emit(report, as_json, title="Embedding index audit")
    if report["mismatched"]:
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    app.add_typer(models_app, name="models")
