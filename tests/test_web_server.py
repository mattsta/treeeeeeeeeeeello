"""The web server as a managed process: start, report, stop, and clean up what it owns."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from treeeeeeeeeeeello import procs

from .conftest import OWNER, WebServer, cli, free_port


def test_background_server_is_registered_and_healthy(web_server: WebServer) -> None:
    assert web_server.get("/healthz").json()["ok"] is True
    proc = procs.get(web_server.name)
    assert proc is not None and proc.owner == OWNER and proc.port == web_server.port
    assert proc.data_dir == str(web_server.data_dir.resolve())


def test_second_background_start_reuses_the_running_server(web_server: WebServer) -> None:
    before = procs.get(web_server.name)
    result = cli("serve", "--background", "--port", str(web_server.port),
                 config=web_server.config, data_dir=web_server.data_dir)
    assert result.returncode == 0, result.stderr
    assert procs.get(web_server.name).pid == before.pid


def test_jobs_page_lists_processes(web_server: WebServer) -> None:
    assert "Processes" in web_server.get("/jobs").text
    fragment = web_server.get("/procs").text
    assert web_server.name in fragment


def test_stopping_the_server_stops_what_it_owns(web_server: WebServer, tmp_path: Path) -> None:
    port = free_port()
    child = procs.spawn("test:owned-by-web", "test",
                        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
                        log_path=tmp_path / "owned.log", port=port, health_url=f"http://127.0.0.1:{port}/",
                        match="http.server", owner=web_server.name, wait_s=30)
    assert procs.stop(web_server.name)
    for _ in range(100):
        if not procs.alive(child.pid):
            break
        time.sleep(0.1)
    assert not procs.alive(child.pid), "the web server exited without stopping the process it owned"
    assert procs.get("test:owned-by-web") is None


def test_report_pages(web_server: WebServer) -> None:
    from treeeeeeeeeeeello.config import AppConfig
    from treeeeeeeeeeeello.local import LocalLayer
    from treeeeeeeeeeeello.store import Store

    from .test_report import seed

    store = Store(AppConfig(path=None, data_dir=web_server.data_dir).db_path)
    LocalLayer(store.conn, actor="test")
    seed(store.conn)
    store.conn.close()

    page = web_server.get("/report")
    assert page.status_code == 200 and "Open cards by last activity" in page.text
    assert web_server.get("/report?workspace=w1&grain=year").status_code == 200
    cards = web_server.get("/report/cards?metric=due:overdue")
    assert cards.status_code == 200 and "card c1" in cards.text
    csv = web_server.get("/report/cards.csv?metric=status:open&board=AAAA")
    assert csv.headers["content-type"].startswith("text/csv")
    assert len(csv.text.strip().splitlines()) == 1 + 5  # header + Alpha's open cards
    assert web_server.get("/report/cards?metric=nope:x").status_code == 400
    assert web_server.get("/report?board=no-such-board").status_code == 404


def test_every_kind_of_page_renders(web_server: WebServer) -> None:
    """The smoke crawl over a seeded store: any HTTP error, server error page or
    template error anywhere fails the build."""
    from treeeeeeeeeeeello import smoke
    from treeeeeeeeeeeello.config import AppConfig
    from treeeeeeeeeeeello.local import LocalLayer
    from treeeeeeeeeeeello.store import Store

    from .test_report import seed

    store = Store(AppConfig(path=None, data_dir=web_server.data_dir).db_path)
    layer = LocalLayer(store.conn, actor="test")
    seed(store.conn)
    layer.update("card", "c1", name="edited locally")  # the audit page has something to show
    from treeeeeeeeeeeello.interchange import importer, load  # an imported source, next to the Trello-shaped one

    example = Path(__file__).parent.parent / "docs" / "examples" / "acme.tix.json"
    importer.import_document(store, load(example), web_server.data_dir, example.parent)
    store.conn.close()
    result = smoke.crawl(web_server.url, max_pages=250, per_pattern=4)
    summary = result.summary()
    assert summary["failures"] == [], summary["failures"]
    urls = [c["url"] for c in result.checked]
    assert any(u.startswith("/b/acme:") for u in urls), "the imported board was not reached"
    assert any(u.startswith("/c/acme:") for u in urls), "an imported card was not reached"
    for prefix in ("/b/", "/c/", "/report/cards?", "/s/", "/audit", "/jobs", "/ops", "/metrics", "/eval", "/explore"):
        assert any(u.startswith(prefix) for u in urls), f"no {prefix}… page was reached; saw {urls}"
