"""Embedding models through the shared functions, the CLI and the web, against a
stand-in llama-server: start and stop, coverage, embedding, audit, replay, verify."""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from treeeeeeeeeeeello import cli, model_tools, procs, resources
from treeeeeeeeeeeello.config import AppConfig, load_config
from treeeeeeeeeeeello.embedding import reference, server, tools
from treeeeeeeeeeeello.embedding.profiles import EmbeddingProfile, from_config
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.models import ModelError
from treeeeeeeeeeeello.resources import GB, Memory
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web.app import create_app

from .conftest import free_port
from .test_report import seed

# Speaks enough of `llama-server --embeddings`: one token per word, and a vector made
# from the text. A text containing "poison" gets a null vector, like a NaN would.
STAND_IN = """#!{python}
import hashlib, json, sys
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer  # HTTPServer looks up its own name: slow
def vector(text):
    if "poison" in text: return [None] * 4
    return [b / 255 + 0.01 for b in hashlib.sha256(text.encode()).digest()[:4]]
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self): self.out({{"status": "ok"}})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/tokenize":
            self.out({{"tokens": body["content"].split()}})
        else:
            self.out({{"data": [{{"index": i, "embedding": vector(t)}} for i, t in enumerate(body["input"])]}})
TCPServer.allow_reuse_address = True
TCPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
"""


def stand_in_vector(text: str) -> list[float]:
    import hashlib

    return [b / 255 + 0.01 for b in hashlib.sha256(text.encode()).digest()[:4]]


@dataclass
class Setup:
    config: AppConfig
    store: Store
    profile: EmbeddingProfile

    def cli(self, *args: str):
        path = str(self.config.path)
        return CliRunner().invoke(cli.app, ["--config", path, *args])


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    binary = tmp_path / "bin" / "llama-server"
    binary.parent.mkdir()
    binary.write_text(STAND_IN.format(python=sys.executable))
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary.parent), prepend=":")
    monkeypatch.setattr(
        resources, "memory", lambda: Memory(100 * GB, 90 * GB, "normal")
    )
    (tmp_path / "tiny.gguf").write_bytes(b"x")
    path = tmp_path / "workspaces.config.toml"
    path.write_text(
        '[settings]\ndata_dir = "data"\n[embedding.profiles.tiny]\ngguf = "tiny.gguf"\n'
        f'reference = "example/tiny"\nport = {free_port()}\ncontext = 200\n'
        'prompts = { query = "find: ", document = "text: " }\n'
    )
    config = load_config(path)
    store = Store(config.db_path)
    LocalLayer(store.conn, actor="test")
    seed(store.conn)
    yield Setup(config, store, from_config(config)[1]["tiny"])
    server.stop(config.data_dir, from_config(config)[1]["tiny"])
    store.conn.close()


@pytest.fixture
def web(setup: Setup) -> Iterator[TestClient]:
    with TestClient(create_app(setup.config)) as client:
        yield client


def finish(web: TestClient, response) -> dict:
    """Wait for the job a button started; returns the finished job."""
    assert response.status_code == 200, response.text
    job_id = re.search(r"/jobs/(\d+)", response.text).group(1)
    for _ in range(200):
        job = web.get(f"/jobs/{job_id}.json").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job never finished: {job}")


def counts(setup: Setup, template: str = "T3") -> tuple[int, int, int]:
    rows = tools.coverage(setup.store.conn, [setup.profile])
    row = next(r for r in rows if r["template"] == template)
    return row["current"], row["stale"], row["missing"]


@pytest.mark.parametrize("template", ["T3", "U-mean", "U-mean/md512c"])
def test_coverage_follows_embedding_and_edits(setup: Setup, template: str) -> None:
    """Also the guard that coverage computes the same hashes the embedder stores."""
    assert counts(setup) == (0, 0, 6)
    done = tools.embed_cards(setup.store.conn, setup.profile, template)
    assert (done["cards"], done["embedded"], done["too_long"]) == (6, 6, [])
    assert counts(setup, template) == (6, 0, 0)
    LocalLayer(setup.store.conn, actor="test").update("card", "c1", name="renamed")
    assert counts(setup, template) == (5, 1, 0)
    tools.embed_cards(setup.store.conn, setup.profile, template)
    assert counts(setup, template) == (6, 0, 0)


def test_too_long_cards_fail_or_are_left_out(setup: Setup) -> None:
    layer = LocalLayer(setup.store.conn, actor="test")
    layer.update("card", "c1", description="word " * 300)
    with pytest.raises(ModelError, match="exceed"):
        tools.embed_cards(setup.store.conn, setup.profile, "T3")
    done = tools.embed_cards(setup.store.conn, setup.profile, "T3", skip_long=True)
    assert done["embedded"] == 5 and done["too_long"][0]["card"] == "c1"
    with pytest.raises(ValueError, match="unknown template"):
        tools.embed_cards(setup.store.conn, setup.profile, "T9")
    with pytest.raises(ValueError, match="unknown purpose"):
        tools.embed_cards(setup.store.conn, setup.profile, "T3", "query")


def test_replay_shows_old_and_new(setup: Setup) -> None:
    conn = setup.store.conn
    tools.embed_cards(conn, setup.profile, "T3")
    [call] = conn.execute("SELECT max(id) FROM model_calls").fetchone()
    result = model_tools.replay(conn, setup.config, call, split=True)
    assert result["invalid"] == 0 and len(result["rows"]) == 6
    row = result["rows"][0]
    assert row["cosine"] == 1.0 and row["recorded"] == row["replayed"] == row["alone"]
    cards = "SELECT count(*) FROM model_call_cards WHERE call_id = ?"
    assert conn.execute(cards, (result["new_call"],)).fetchone()[0] == 6
    picked = model_tools.replay(conn, setup.config, call, only=[3, 1])
    assert [r["input"] for r in picked["rows"]] == [3, 1]
    with pytest.raises(ValueError, match="inputs 0 to 5"):
        model_tools.replay(conn, setup.config, call, only=[6])
    with pytest.raises(LookupError):
        model_tools.replay(conn, setup.config, 9999)
    alone = result["rows"][0]["alone_call"]  # one text sent: linked to its card only
    assert conn.execute(cards, (alone,)).fetchone()[0] == 1
    with pytest.raises(ModelError, match="not a configured"):
        model_tools.replay(conn, replace(setup.config, embedding=None), call)


def test_replay_reports_invalid_vectors(setup: Setup) -> None:
    server.start(setup.config.data_dir, setup.profile)
    body = json.dumps({"model": "tiny", "input": ["fine", "poison"]})
    setup.store.conn.execute(
        "INSERT INTO model_calls (id, at, purpose, method, url, model, request_headers, request_body)"
        " VALUES (77, '2026-01-01T00:00:00Z', 'x', 'POST', 'http://x/v1/embeddings', 'tiny', '{}', ?)",
        (body,),
    )
    result = model_tools.replay(setup.store.conn, setup.config, 77)
    assert result["invalid"] == 1
    fine, poison = result["rows"]
    assert fine["recorded"] is None and fine["replayed"]["valid"]
    assert not poison["replayed"]["valid"] and poison["cosine"] is None


def test_replay_goes_through_the_memory_guard(setup: Setup, monkeypatch) -> None:
    tools.embed_cards(setup.store.conn, setup.profile, "T3")
    server.stop(setup.config.data_dir, setup.profile)
    monkeypatch.setattr(resources, "memory", lambda: Memory(100 * GB, GB, "normal"))
    with pytest.raises(ModelError, match="must stay free"):
        model_tools.replay(setup.store.conn, setup.config, 1)
    assert procs.get("embed:tiny") is None


def fake_reference(monkeypatch, prompts: dict[str, str]) -> None:
    def encode(_model, texts, prompt="", **_):
        return SimpleNamespace(
            prompts=prompts,
            vectors=[stand_in_vector(prompt + t) for t in texts],
            versions={},
        )

    monkeypatch.setattr(reference, "encode", encode)


def test_audit_lists_each_check(setup: Setup, monkeypatch) -> None:
    conn, data_dir = setup.store.conn, setup.config.data_dir
    fake_reference(monkeypatch, {"query": "find: ", "document": "text: "})
    [good] = tools.audit(conn, conn, data_dir, [setup.profile])
    assert good["verdict"] == "PASS" and all(c["ok"] for c in good["checks"])
    fake_reference(monkeypatch, {"query": "other: "})
    [bad] = tools.audit(conn, conn, data_dir, [setup.profile])
    assert bad["verdict"] == "FAIL"
    assert [c["ok"] for c in bad["checks"]] == [False, True, True, True]


def test_audit_reports_a_profile_that_cannot_start(setup: Setup) -> None:
    setup.profile.gguf.unlink()
    conn = setup.store.conn
    [r] = tools.audit(conn, conn, setup.config.data_dir, [setup.profile])
    assert r["verdict"] == "FAIL" and "model file not found" in r["error"]


def test_cli(setup: Setup, monkeypatch) -> None:
    assert '"missing": 6' in setup.cli("embed", "coverage", "--json").output
    embedded = setup.cli("embed", "cards", "--template", "U-mean")
    assert "6 cards embedded with tiny U-mean/document" in embedded.output
    units = json.loads(setup.cli("embed", "units", "--card", "c1", "--json").output)
    assert units[0]["kind"] == "head" and "card c1" in units[0]["text"]
    assert "T5: T4 + comments" in setup.cli("embed", "templates", "--card", "c1").output
    [status] = json.loads(setup.cli("embed", "status", "--json").output)
    assert status["healthy"] and status["model_file"] == "tiny.gguf"
    [call] = setup.store.conn.execute("SELECT min(id) FROM model_calls").fetchone()
    replay = setup.cli("models", "replay", str(call), "--compare", "--json")
    rows = json.loads(replay.output[replay.output.index("[") :])
    assert rows[0]["batch"] == "ok" and rows[0]["cosine_to_recorded"] == 1.0
    assert setup.cli("models", "verify").exit_code == 0
    setup.store.conn.execute("UPDATE embeddings SET vector = zeroblob(16)")
    setup.store.conn.commit()
    assert setup.cli("models", "verify").exit_code == 1
    assert setup.cli("models", "replay", "9999").exit_code == 1
    fake_reference(monkeypatch, {})
    assert "PASS" in setup.cli("embed", "audit", "--json").output
    kinds = json.loads(setup.cli("models", "profile-text", "--json").output)
    assert kinds[0]["kind"] == "title" and kinds[0]["units"] == 6


def test_the_models_page(setup: Setup, web: TestClient, monkeypatch) -> None:
    page = web.get("/models/embeddings").text
    assert "tiny" in page and "/models/actions/embed-start%3Atiny" in page

    started = finish(web, web.post("/models/actions/embed-start:tiny"))
    assert started["status"] == "done" and server.healthy(setup.profile)
    assert "/models/actions/embed-stop%3Atiny" in web.get("/models/embeddings").text

    form = {"profile": "tiny", "template": "T3"}
    assert (
        finish(web, web.post("/models/embeddings/embed", data=form))["status"] == "done"
    )
    page = web.get("/models/embeddings").text
    assert "6 of 6 open cards have current vectors" in re.sub(r"\s+", " ", page)
    for _ in range(100):
        coverage = web.get("/models/embeddings/coverage").text
        if "Stale:" in coverage:
            break
        time.sleep(0.05)
    assert '<td class="num">6</td>' in coverage

    fake_reference(monkeypatch, {"query": "other: "})
    finish(web, web.post("/models/embeddings/audit", data={"profile": "tiny"}))
    for _ in range(2):  # the latest result stays visible
        page = web.get("/models/embeddings").text
        assert "prompts equal the published config" in page
        assert '<span class="badge warn">fail</span>' in page
    finish(web, web.post("/models/embeddings/lengths"))
    assert "6 open cards" in web.get("/models/embeddings").text

    assert (
        web.post("/models/embeddings/embed", data={"profile": "x"}).status_code == 404
    )
    bad = {"profile": "tiny", "template": "T9"}
    assert web.post("/models/embeddings/embed", data=bad).status_code == 400
    assert web.post("/models/actions/backup").status_code == 404

    finish(web, web.post("/models/actions/embed-stop:tiny"))
    assert not server.healthy(setup.profile)


def test_verify_and_replay_on_the_call_pages(setup: Setup, web: TestClient) -> None:
    tools.embed_cards(setup.store.conn, setup.profile, "T3")
    finish(web, web.post("/models/verify"))
    assert "all match" in web.get("/models").text
    setup.store.conn.execute(
        "UPDATE embeddings SET vector = zeroblob(16) WHERE item_key = 'c1'"
    )
    setup.store.conn.commit()
    finish(web, web.post("/models/verify"))
    page = web.get("/models").text
    assert "Mismatches" in page and "<code>c1</code>" in page

    assert "Send it again" in web.get("/models/1").text
    finish(web, web.post("/models/1/replay", data={"split": "true"}))
    page = web.get("/models/1").text
    assert "Replayed as" in page and "sent alone" in page and "4 dims" in page
    assert web.post("/models/9999/replay").status_code == 404


def test_a_failed_job_is_shown_on_the_page(setup: Setup, web: TestClient) -> None:
    setup.profile.gguf.unlink()
    job = finish(web, web.post("/models/actions/embed-start:tiny"))
    assert job["status"] == "failed"
    assert "model file not found" in web.get("/models/embeddings").text


def test_exact_text_of_a_card(setup: Setup, web: TestClient) -> None:
    tools.embed_cards(setup.store.conn, setup.profile, "U-mean")
    assert "/c/c1/embedding-text" in web.get("/c/c1/models").text
    page = web.get("/c/c1/embedding-text").text
    assert "text: Alpha › Doing › card c1" in page and "head:c1:0" in page
    assert web.get("/c/nope/embedding-text").status_code == 404
    assert web.get("/c/c1/embedding-text?profile=nope").status_code == 404


def test_read_only_pages_offer_no_actions(setup: Setup) -> None:
    tools.embed_cards(setup.store.conn, setup.profile, "T3")
    with TestClient(create_app(setup.config, read_only=True)) as web:
        for path in ("/models", "/models/embeddings", "/models/1"):
            page = web.get(path)
            assert page.status_code == 200, path
            assert not re.search(r'hx-post="/models', page.text), path
        assert web.get("/models/chat").status_code == 200
        assert web.get("/models/embeddings/coverage").status_code == 200
        assert web.post("/models/1/replay").status_code == 403
