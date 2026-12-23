"""The audit page beyond the op log: patch check and repair, any run's API calls,
attachment files; the API snapshot; and every new page in read-only mode."""

from __future__ import annotations

import httpx

from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.interchange import exports
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .conftest import WebServer, cli, free_port
from .test_exports import export, web  # noqa: F401 - `web` is a fixture


def test_patches_are_checked_and_repaired(web: WebServer) -> None:  # noqa: F811
    with Store(AppConfig(path=None, data_dir=web.data_dir).db_path) as store:
        layer = LocalLayer(store.conn, actor="test")
        card = store.conn.execute("SELECT id FROM cards LIMIT 1").fetchone()[0]
        layer.update("card", card, name="mine")
        assert "patches match" in web.get("/audit/patches").text
        store.conn.execute('UPDATE local_patches SET patch = \'{"name": "tampered"}\'')
        store.conn.commit()
        found = web.get("/audit/patches").text
        assert "1 local patch does not match" in found and "/audit/repair" in found
        repaired = web.post("/audit/repair").text
        assert "1 row differed" in repaired and "patches match" in repaired
        assert layer.card(card)["name"] == "mine"
        assert layer.verify() == []


def test_audit_shows_any_runs_calls_and_attachment_files(web: WebServer) -> None:  # noqa: F811
    with Store(AppConfig(path=None, data_dir=web.data_dir).db_path) as store:
        run = store.start_run("home", "full")
        with store.transaction() as conn:
            conn.executemany(
                "INSERT INTO api_calls (sync_run_id, at, method, path, params, status, attempt,"
                " duration_ms, response_bytes) VALUES (?, '2026-01-01T00:00:00Z', 'GET', ?, '{}', 200, 1, 5, 9)",
                [(run, f"/boards/{i}") for i in range(120)],
            )
    page = web.get(f"/audit?run={run}").text
    assert "/boards/99<" in page and "/boards/100<" not in page
    assert "/boards/119<" in web.get(f"/audit?run={run}&calls=1000").text
    assert "made no API calls" in web.get("/audit?run=1").text
    assert "login-spec.md" in web.get("/attachments").text
    assert "Every file is stored" in web.get("/attachments?missing=1").text
    assert web.get("/attachments?page=9").status_code == 200


def test_read_only_pages_work_without_controls(web: WebServer) -> None:  # noqa: F811
    export(web, what="store")
    port = free_port()
    started = cli(
        "serve",
        "--read-only",
        "--background",
        "--port",
        str(port),
        config=web.config,
        data_dir=web.data_dir,
    )
    assert started.returncode == 0, started.stderr
    base = f"http://127.0.0.1:{port}"
    try:
        for path in (
            "/changes",
            "/exports",
            "/sources",
            "/audit",
            "/audit/patches",
            "/attachments",
            "/spec",
        ):
            page = httpx.get(base + path, timeout=30)
            assert page.status_code == 200, (path, page.text[:300])
            main = page.text.partition("<main>")[2] or page.text
            assert "hx-post=" not in main, path
        (kept,) = exports.kept(web.data_dir)
        sent = httpx.get(f"{base}/exports/{kept['id']}/file", timeout=30)
        assert sent.status_code == 200 and sent.json()["boards"]
        assert httpx.post(f"{base}/exports", timeout=30).status_code == 403
        assert httpx.post(f"{base}/audit/repair", timeout=30).status_code == 403
    finally:
        cli("procs", "stop", f"web:{port}", config=web.config, data_dir=web.data_dir)


def test_the_api_snapshot(web: WebServer) -> None:  # noqa: F811
    page = web.get("/spec?q=/boards/{id}&path=/boards/{id}&schema=Card")
    assert page.status_code == 200 and "GET <code>/boards/{id}</code>" in page.text
    assert web.get("/spec?schema=Nope").status_code == 404
    assert web.get("/spec?path=/nope").status_code == 404
