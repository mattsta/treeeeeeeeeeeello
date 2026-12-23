"""The chat model's status and test, memory as the guard sees it, and secrets kept out."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from treeeeeeeeeeeello import chat, model_tools, operations, procs, resources
from treeeeeeeeeeeello.config import AppConfig, ChatServerConfig
from treeeeeeeeeeeello.resources import GB
from treeeeeeeeeeeello.web.app import create_app

from .conftest import free_port
from .test_categorize import KEY, fake, settings, store  # noqa: F401 - fixtures
from .test_embedding_tools import finish
from .test_resources import machine, session  # noqa: F401 - fixtures


def config_for(settings: chat.ChatSettings, **changes) -> AppConfig:  # noqa: F811
    model = replace(settings.model, **changes)
    return AppConfig(path=None, data_dir=settings.data_dir, models=model)


@pytest.fixture(autouse=True)
def roomy(machine) -> None:  # noqa: F811
    machine(available=90)


def test_attached_and_the_key_is_never_shown(settings) -> None:  # noqa: F811
    now = chat.status(config_for(settings))
    assert now["state"] == "attached" and now["served"] == ["fake-model"]
    assert now["api_key"].startswith("file ") and KEY not in json.dumps(now)


def test_states_when_nothing_or_something_else_answers(
    settings,  # noqa: F811
    machine,  # noqa: F811
    tmp_path: Path,
) -> None:
    def status(**changes) -> dict:
        return chat.status(config_for(settings, **changes))

    nowhere = f"http://127.0.0.1:{free_port()}/v1"
    assert chat.status(AppConfig(None, tmp_path))["state"] == "not configured"
    assert status(chat_model="other")["fix"].startswith("set chat_model")
    assert "refused the API key" in status(api_key_file=None)["detail"]
    assert "nothing is running" in status(base_url=nowhere)["detail"]
    gguf = tmp_path / "m.gguf"
    server = ChatServerConfig(gguf=gguf, port=free_port())
    assert "missing" in status(base_url=nowhere, server=server)["detail"]
    gguf.write_bytes(b"x")
    now = status(base_url=nowhere, server=server)
    assert now["state"] == "would start" and now["guard"]["allowed"]
    machine(available=90, servers=(20,))
    now = status(base_url=nowhere, server=server)
    assert now["state"] == "would be refused" and "two big models" in now["detail"]
    assert now["memory"]["model_servers"][0]["big"]
    assert procs.get(chat.PROC_NAME) is None


def test_the_key_is_not_quoted_when_it_cannot_be_sent(settings) -> None:  # noqa: F811
    settings.model.api_key_file.write_text("bad\x01secret\n")
    now = chat.status(config_for(settings))
    assert now["state"] == "unusable" and "secret" not in json.dumps(now)


def test_the_test_prompt_holds_no_card_data(store, settings, fake) -> None:  # noqa: F811
    fake.answer = lambda _texts: "ready"
    result = chat.test(settings, store.conn)
    assert result["answer"] == "ready" and result["latency_ms"] > 0
    call = store.conn.execute("SELECT * FROM model_calls").fetchone()
    sent = json.loads(call["request_body"])
    assert sent["messages"] == [{"role": "user", "content": chat.TEST_PROMPT}]
    assert not store.conn.execute("SELECT 1 FROM model_call_cards").fetchone()
    assert KEY not in "".join(str(v) for v in dict(call).values())
    with pytest.raises(chat.ChatError, match="no chat model"):
        chat.test(None, store.conn)


def test_a_test_starts_our_own_server_and_stops_it(session) -> None:  # noqa: F811
    s = session()
    result = chat.test(s.settings, s.conn)
    assert result["answer"] == "hello" and procs.get(chat.PROC_NAME) is None


@pytest.fixture
def config(store, settings) -> AppConfig:  # noqa: F811
    """The fake server configured, with a store where the app expects it."""
    config = replace(config_for(settings), data_dir=settings.data_dir / "data")
    from treeeeeeeeeeeello.local import LocalLayer
    from treeeeeeeeeeeello.store import Store

    from .test_report import seed

    with Store(config.db_path) as s:
        LocalLayer(s.conn, actor="test")
        seed(s.conn)
    return config


def test_operation_and_page(config, fake) -> None:  # noqa: F811
    fake.answer = lambda _texts: "ready <b>now</b>"
    ctx = operations.OperationContext(config)
    steps: list[str] = []
    result = operations.get(ctx, "chat-test").run(ctx, lambda m, *_: steps.append(m))
    assert result["model"] == "fake-model" and "ready" in steps[-1]
    with TestClient(create_app(config)) as web:
        status = web.get("/models/chat").text
        assert "attached" in status and "fake-model" in status and KEY not in status
        job = finish(web, web.post("/models/actions/chat-test"))
        assert job["status"] == "done"
        page = web.get("/models/embeddings").text
        assert "ready &lt;b&gt;now" in page and KEY not in page


def test_a_chat_call_can_be_replayed(config, fake) -> None:  # noqa: F811
    from treeeeeeeeeeeello.store import Store

    fake.answer = lambda _texts: "first"
    with Store(config.db_path) as s:
        call = chat.test(chat.from_config(config), s.conn)["call"]
        fake.answer = lambda _texts: "second"
        result = model_tools.replay(s.conn, config, call)
        assert (result["recorded"], result["replayed"]) == ("first", "second")
    with TestClient(create_app(config)) as web:
        finish(web, web.post(f"/models/{call}/replay"))
        page = web.get(f"/models/{call}").text
        assert "new answer" in page and "second" in page


def test_secrets_in_command_lines_are_removed() -> None:
    line = "llama-server --api-key abc --api-key-file /k --hf-token=xyz -c 1"
    shown = resources.redact(line)
    assert "abc" not in shown and "xyz" not in shown and "--api-key-file /k" in shown


def test_memory_overview_and_decision(machine) -> None:  # noqa: F811
    machine(available=40, pressure="warning", servers=(20, 1))
    now = resources.overview()
    assert (now["available_gb"], now["tight"]) == (40, True)
    assert [s["big"] for s in now["model_servers"]] == [True, False]
    refused = resources.decision("m", GB)
    assert not refused["allowed"] and "memory pressure" in refused["reason"]
    machine(available=40)
    assert resources.decision("m", GB)["allowed"]
