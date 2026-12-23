"""llm.categorize against a fake chat server: what is asked, reused, retried and refused."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from treeeeeeeeeeeello.chat import ChatError, ChatSettings
from treeeeeeeeeeeello.config import ConfigError, ModelConfig, load_config
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.models import call_detail
from treeeeeeeeeeeello.plugins import cards, runner, synthetic
from treeeeeeeeeeeello.plugins.base import PluginError
from treeeeeeeeeeeello.plugins.categorize import FAILED
from treeeeeeeeeeeello.store import Store

from .test_report import seed

KEY = "sekrit"
Answer = Callable[[dict[str, str]], object]


class FakeChat:
    """An OpenAI-compatible server; `answer` maps {number: card text} to its reply."""

    def __init__(self) -> None:
        self.asked: list[dict[str, str]] = []
        self.fail_next: list[int] = []
        self.answer: Answer = lambda texts: {n: "infra" for n in texts}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                pass

            def reply(self, status: int, body: object) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def authorized(self) -> bool:
                if self.headers.get("Authorization") == f"Bearer {KEY}":
                    return True
                self.reply(401, {"error": "Invalid API Key"})
                return False

            def do_GET(self) -> None:
                if self.authorized():
                    self.reply(200, {"data": [{"id": "fake-model"}]})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not self.authorized():
                    return
                if fake.fail_next:
                    self.reply(fake.fail_next.pop(0), {"error": "nope"})
                    return
                texts = dict(
                    re.findall(
                        r'<card number="(\d+)">\n(.*?)\n</card>',
                        body["messages"][-1]["content"],
                        re.DOTALL,
                    )
                )
                fake.asked.append(texts)
                content = fake.answer(texts)
                if not isinstance(content, str):
                    content = json.dumps(content)
                self.reply(200, {"choices": [{"message": {"content": content}}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake() -> Iterator[FakeChat]:
    server = FakeChat()
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture
def settings(fake: FakeChat, tmp_path: Path) -> ChatSettings:
    key = tmp_path / "chat.key"
    key.write_text(f"# comment\n{KEY}\n")
    model = ModelConfig(base_url=fake.url, chat_model="fake-model", api_key_file=key)
    return ChatSettings(model, tmp_path)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "store.sqlite3")
    LocalLayer(s.conn, actor="test")
    seed(s.conn)
    yield s
    s.conn.close()


def categorize(store: Store, settings: ChatSettings | None, **params):
    params = {"categories": ["infra", "home"], **params}
    _, results = runner.run(
        store.conn,
        runner.get("llm.categorize"),
        params,
        cards.load(store.conn),
        {},
        chat=settings,
    )
    return {r.card_id: r.detail["label"] for r in results}


def test_labels_every_card_and_redacts_the_key(store, settings, fake) -> None:
    labels = categorize(store, settings)
    assert set(labels.values()) == {"infra"} and len(labels) == 7
    assert len(fake.asked) == 1
    call = store.conn.execute("SELECT * FROM model_calls").fetchone()
    recorded = "".join(str(v) for v in call_detail(store.conn, call["id"]).values())
    assert "fake-model" in recorded and KEY not in recorded
    assert (
        store.conn.execute("SELECT count(*) FROM model_call_cards").fetchone()[0] == 7
    )


def test_unchanged_cards_are_not_asked_again(store, settings, fake) -> None:
    categorize(store, settings)
    LocalLayer(store.conn, actor="test").update("card", "c1", name="renamed")
    categorize(store, settings)
    assert [len(a) for a in fake.asked] == [7, 1] and "renamed" in fake.asked[1]["1"]
    categorize(store, settings, categories=["infra", "garden"])
    assert len(fake.asked[2]) == 7  # other categories: a new question for every card


def test_invalid_answers_are_retried_alone_then_reported(store, settings, fake) -> None:
    def answer(texts: dict[str, str]) -> object:
        return {n: "bogus" if "card c2" in t else "home" for n, t in texts.items()}

    fake.answer = answer
    labels = categorize(store, settings)
    assert labels.pop("c2") == FAILED and set(labels.values()) == {"home"}
    assert [len(a) for a in fake.asked] == [7, 1, 1]
    fake.answer = lambda texts: {n: "infra" for n in texts}
    assert categorize(store, settings)["c2"] == "infra"  # a failure is not remembered


def test_not_json_and_refused_batches_fall_back_to_single_cards(
    store, settings, fake
) -> None:
    fake.answer = lambda t: "sorry" if len(t) > 1 else {"1": "infra"}
    assert set(categorize(store, settings).values()) == {"infra"}
    fake.fail_next = [400]  # e.g. a batch longer than the context
    assert set(categorize(store, settings, instructions="x").values()) == {"infra"}


def test_a_failed_server_is_asked_once_more_then_reported(
    store, settings, fake
) -> None:
    fake.fail_next = [500]
    assert set(categorize(store, settings).values()) == {"infra"}
    fake.fail_next = [500, 500]
    with pytest.raises(Exception, match="HTTP 500"):
        categorize(store, settings, instructions="again")


def test_a_board_groups_cards_by_category(store, settings, fake) -> None:
    fake.answer = lambda texts: {
        n: "home" if "card c1" in t else "(none of these)" for n, t in texts.items()
    }
    synthetic.define(
        store.conn,
        "By kind",
        '[classify]\nplugin = "llm.categorize"\ncategories = { infra = "servers", home = "" }\n'
        '[layout]\ngroup_by = "category"\n',
    )
    build = synthetic.build(store.conn, "By kind", chat=settings)
    lists = store.conn.execute(
        "SELECT list_name, count(*) FROM synthetic_placements WHERE build_id = ?"
        " GROUP BY list_name ORDER BY min(list_pos)",
        (build,),
    ).fetchall()
    assert [tuple(r) for r in lists] == [("home", 1), ("(none of these)", 6)]


def test_clear_refusals(store, settings, fake, tmp_path: Path) -> None:
    with pytest.raises(PluginError, match="needs a chat model"):
        categorize(store, None)
    with pytest.raises(PluginError, match="at least two"):
        categorize(store, settings, categories=["one"])

    def using(**changes) -> ChatSettings:
        return replace(settings, model=replace(settings.model, **changes))

    with pytest.raises(ChatError, match="refused the API key"):
        categorize(store, using(api_key_file=None))
    with pytest.raises(ChatError, match="would leave this machine"):
        categorize(store, using(base_url="https://api.example.com/v1"))
    with pytest.raises(ChatError, match="offers"):
        categorize(store, using(chat_model="other"))
    with pytest.raises(ChatError, match="no chat server is running"):
        categorize(store, using(base_url="http://127.0.0.1:9/v1"))
    assert not fake.asked


def test_local_config_file_is_layered_on_top(tmp_path: Path) -> None:
    main = tmp_path / "workspaces.config.toml"
    main.write_text(
        '[settings]\ndata_dir = "data"\n[models]\nbase_url = "http://x/v1"\n'
    )
    (tmp_path / "workspaces.config.local.toml").write_text(
        '[models]\nchat_model = "m"\napi_key_file = "k"\n[models.server]\ngguf = "m.gguf"\n'
    )
    config = load_config(main)
    assert config.models and config.models.server
    assert (config.models.base_url, config.models.chat_model) == ("http://x/v1", "m")
    assert config.models.api_key_file == (tmp_path / "k").resolve()
    assert config.models.server.gguf == (tmp_path / "m.gguf").resolve()
    assert config.data_dir == tmp_path / "data"
    main.write_text('[models]\nbase_url = "http://x/v1"\ntypo = 1\n')
    with pytest.raises(ConfigError, match="typo"):
        load_config(main)


def test_an_interrupted_run_keeps_its_answers(
    store, settings, fake, monkeypatch
) -> None:
    monkeypatch.setattr("treeeeeeeeeeeello.plugins.categorize.BATCH_CARDS", 3)

    def answer(texts: dict[str, str]) -> object:
        fake.fail_next = [500, 500]  # everything after the first batch fails
        return {n: "infra" for n in texts}

    fake.answer = answer
    with pytest.raises(Exception, match="HTTP 500"):
        categorize(store, settings)
    fake.fail_next = []
    fake.answer = lambda texts: {n: "home" for n in texts}
    labels = list(categorize(store, settings).values())
    assert (labels.count("infra"), labels.count("home")) == (3, 4)
