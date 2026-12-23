"""Exports and adapter checks on the web, and the audit page's repair: same results as the CLI."""

from __future__ import annotations

import io
import json
import re
import time
import zipfile
from pathlib import Path

import httpx
import pytest

from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.interchange import exports, importer, load
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer, cli, free_port

EXAMPLE = Path(__file__).parent.parent / "docs" / "examples" / "acme.tix.json"
FIXTURES = Path(__file__).parent / "fixtures" / "adapters"


def import_example(data_dir: Path) -> None:
    with Store(AppConfig(path=None, data_dir=data_dir).db_path) as store:
        LocalLayer(store.conn, actor="test")
        importer.import_document(store, load(EXAMPLE), data_dir, EXAMPLE.parent)


@pytest.fixture
def web(web_server: WebServer) -> WebServer:
    import_example(web_server.data_dir)
    return web_server


def finish(web: WebServer, started: httpx.Response) -> str:
    """Follow a job fragment until it stops asking for itself."""
    assert started.status_code == 200, started.text
    text = started.text
    for _ in range(300):
        again = re.search(r'class="job-wait" hx-get="([^"]+)"', text)
        if not again:
            return text
        time.sleep(0.1)
        text = web.get(again.group(1)).text
    raise AssertionError(f"the job never finished: {text[:500]}")


def export(web: WebServer, **form: str) -> httpx.Response:
    text = finish(web, web.post("/exports", data=form))
    return web.get(re.search(r'href="(/exports/[^"]+/file)"', text).group(1))


def test_the_whole_store(web: WebServer) -> None:
    sent = export(web, what="store")
    assert "attachment" in sent.headers["content-disposition"]
    by_cli = cli("export", config=web.config, data_dir=web.data_dir)
    assert sent.json() == json.loads(by_cli.stdout)
    assert "whole-store.json" in web.get("/exports").text


def test_a_board_or_workspace_comes_back_as_it_was(
    web: WebServer, tmp_path: Path
) -> None:
    page = web.get("/exports").text
    board = re.search(r'value="(board:acme:[^"]+)"', page).group(1)
    workspace = re.search(r'value="(workspace:acme:[^"]+)"', page).group(1)
    for what in (board, workspace):
        sent = export(web, what=what, key="copy", files="true", local_edits="true")
        archive = zipfile.ZipFile(io.BytesIO(sent.content))
        documents = [n for n in archive.namelist() if n.endswith(".tix.json")]
        assert len(documents) == 1 and len(archive.namelist()) == 2  # and login-spec.md
        doc = json.loads(archive.read(documents[0]))
        assert doc["source"]["key"] == "copy"
        assert len(doc["boards"][0]["cards"]) == 3
    alone = export(web, what=board).json()  # no files: a plain document
    out = tmp_path / "out.tix.json"
    by_cli = cli(
        "interchange",
        "export",
        "--board",
        board.removeprefix("board:"),
        "--mirror-only",
        "--no-files",
        "-o",
        str(out),
        config=web.config,
        data_dir=web.data_dir,
    )
    assert by_cli.returncode == 0, by_cli.stderr
    assert alone["boards"] == json.loads(out.read_text())["boards"]


def test_only_kept_exports_are_served(web: WebServer) -> None:
    assert web.post("/exports", data={"what": "board:nope"}).status_code == 404
    assert web.post("/exports", data={"what": "../etc"}).status_code == 400
    assert web.post("/exports", data={"what": "store", "key": "A b"}).status_code == 400
    secret = web.data_dir / "exports" / "mine"
    secret.mkdir(parents=True)
    (secret / "meta.json").write_text("{}")
    for name in ("mine", "..", "%2e%2e%2fmine", "20260101T000000-000000000000"):
        assert web.get(f"/exports/{name}/file").status_code == 404, name
    export(web, what="store")
    (kept,) = exports.kept(web.data_dir)
    assert web.post("/exports/mine/delete").status_code == 404 and secret.exists()
    assert web.post(f"/exports/{kept['id']}/delete").status_code == 204
    assert exports.kept(web.data_dir) == []


def test_a_failed_export_leaves_nothing(tmp_path: Path) -> None:
    import_example(tmp_path)
    with Store(AppConfig(path=None, data_dir=tmp_path).db_path) as store:

        def stop(*_args) -> None:
            raise RuntimeError("cancelled")

        with pytest.raises(RuntimeError):
            exports.build(store.conn, tmp_path, None, "all", progress=stop)
        assert not store.conn.in_transaction
    assert list((tmp_path / "exports").iterdir()) == []


def test_adapters_are_listed_and_checked(web: WebServer) -> None:
    page = web.get("/sources").text
    listed = json.loads(
        cli(
            "interchange",
            "adapters",
            "--json",
            config=web.config,
            data_dir=web.data_dir,
        ).stdout
    )
    assert listed and all(f"<b>{a['name']}</b>" in page for a in listed)
    assert "interchange new-adapter" in page

    def check(adapter: str, name: str, payload: bytes) -> str:
        return finish(
            web,
            web.post(
                "/sources/check",
                data={"adapter": adapter},
                files={"file": (name, payload)},
            ),
        )

    good = check("csv", "tasks.csv", (FIXTURES / "tasks.csv").read_bytes())
    assert "conforms" in good and "does not conform" not in good
    assert good.count("✓ passed") == 7
    bad = check("trello-json", "<b>x.json", b"not json")
    assert "does not conform" in bad and "✗ failed" in bad and "<b>x" not in bad
    refused = web.post(
        "/sources/check", data={"adapter": "nope"}, files={"file": ("a", b"b")}
    )
    assert refused.status_code == 400
    # A sample is only read: neither kept as an upload nor imported.
    assert not (web.data_dir / "imports").exists()
    assert "tasks.csv" not in web.get("/sources").text


def test_a_broken_adapter_file_is_reported_on_the_page(web: WebServer) -> None:
    folder = web.config.parent / "adapters"
    folder.mkdir()
    (folder / "broken.py").write_text("raise RuntimeError('half written')\n")
    web.config.write_text(
        web.config.read_text() + '\n[interchange]\nadapters = ["adapters"]\n'
    )
    port = free_port()
    started = cli(
        "serve",
        "--background",
        "--port",
        str(port),
        config=web.config,
        data_dir=web.data_dir,
    )
    assert started.returncode == 0, started.stderr
    try:
        page = httpx.get(f"http://127.0.0.1:{port}/sources", timeout=30)
    finally:
        cli("procs", "stop", f"web:{port}", config=web.config, data_dir=web.data_dir)
    assert page.status_code == 200
    assert "half written" in page.text and "<b>csv</b>" in page.text
