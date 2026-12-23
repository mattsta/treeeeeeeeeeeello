"""The chat model: what a request would meet right now, and a tiny test."""

from __future__ import annotations

import typer
from rich.markup import escape

from ..models import ModelError
from ..store import Store
from .common import JsonOpt, emit, err, fail, state

chat_app = typer.Typer(
    no_args_is_help=True,
    help="The chat model of the config: its state, and a test prompt.",
)


@chat_app.command("status")
def chat_status(as_json: JsonOpt = False) -> None:
    """Is a server running or would one be started, what does it serve, and what would
    the memory guard decide right now. Starts nothing."""
    from .. import chat

    now = chat.status(state.config(), state.env_file)
    if as_json:
        emit(now, True)
        return
    memory, own, guard = now["memory"], now["own_server"], now["guard"]
    big = [f"pid {s['pid']} {s['gb']} GB" for s in memory["model_servers"] if s["big"]]
    rows = {
        "state": now["state"],
        "detail": now["detail"],
        "to fix": now["fix"] or None,
        "model": now["model"],
        "base_url": now["base_url"],
        "api key from": now["api_key"],
        "served": ", ".join(now["served"] or ()) or None,
        "own server": f"port {own['port']}, {own['gguf']}" if own else None,
        "guard": None,
        "memory": "can't be measured here",
        "big model servers": "; ".join(big) or "none",
    }
    if guard:
        verdict = "would start it" if guard["allowed"] else "would refuse"
        rows["guard"] = f"{verdict}: {guard['reason']}"
    if memory["total_gb"] is not None:
        rows["memory"] = (
            f"{memory['available_gb']} of {memory['total_gb']} GB available, "
            f"pressure {memory['pressure']}"
        )
    shown = {
        k: escape(v) if v else v for k, v in rows.items()
    }  # "[models]" is not markup
    emit(shown, False, title="Chat model")


@chat_app.command("test")
def chat_test(as_json: JsonOpt = False) -> None:
    """Send one tiny fixed prompt (no card data) and show the answer and its latency.
    May start the configured server, after the memory check, and stops it again."""
    from .. import chat

    config = state.config()
    try:
        with Store(config.db_path) as store:
            result = chat.test(
                chat.from_config(config, state.env_file),
                store.conn,
                lambda m, *_: err.print(f"  {m}"),
            )
    except ModelError as exc:
        fail(str(exc))
        return
    emit(result, as_json, title="Chat model test")


def register(app: typer.Typer) -> None:
    app.add_typer(chat_app, name="chat")
