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


def test_second_background_start_reuses_the_running_server(
    web_server: WebServer,
) -> None:
    before = procs.get(web_server.name)
    result = cli(
        "serve",
        "--background",
        "--port",
        str(web_server.port),
        config=web_server.config,
        data_dir=web_server.data_dir,
    )
    assert result.returncode == 0, result.stderr
    assert procs.get(web_server.name).pid == before.pid


def test_jobs_page_lists_processes(web_server: WebServer) -> None:
    assert "Processes" in web_server.get("/jobs").text
    fragment = web_server.get("/procs").text
    assert web_server.name in fragment


def test_stopping_the_server_stops_what_it_owns(
    web_server: WebServer, tmp_path: Path
) -> None:
    port = free_port()
    child = procs.spawn(
        "test:owned-by-web",
        "test",
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        log_path=tmp_path / "owned.log",
        port=port,
        health_url=f"http://127.0.0.1:{port}/",
        match="http.server",
        owner=web_server.name,
        wait_s=30,
    )
    assert procs.stop(web_server.name)
    for _ in range(100):
        if not procs.alive(child.pid):
            break
        time.sleep(0.1)
    assert not procs.alive(child.pid), (
        "the web server exited without stopping the process it owned"
    )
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
    layer.update(
        "card", "c1", name="edited locally"
    )  # the audit page has something to show
    from treeeeeeeeeeeello.interchange import (  # an imported source, next to the Trello-shaped one
        importer,
        load,
    )

    example = Path(__file__).parent.parent / "docs" / "examples" / "acme.tix.json"
    importer.import_document(store, load(example), web_server.data_dir, example.parent)
    store.conn.close()
    result = smoke.crawl(web_server.url, max_pages=250, per_pattern=4)
    summary = result.summary()
    assert summary["failures"] == [], summary["failures"]
    urls = [c["url"] for c in result.checked]
    assert any(u.startswith("/b/acme:") for u in urls), (
        "the imported board was not reached"
    )
    assert any(u.startswith("/c/acme:") for u in urls), (
        "an imported card was not reached"
    )
    for prefix in (
        "/b/",
        "/c/",
        "/report/cards?",
        "/s/",
        "/audit",
        "/jobs",
        "/ops",
        "/metrics",
        "/eval",
        "/explore",
    ):
        assert any(u.startswith(prefix) for u in urls), (
            f"no {prefix}… page was reached; saw {urls}"
        )


RESULT = (
    'class="source-result"'  # the preview/import result fragment (not the job-wait one)
)


def _poll(web_server: WebServer, url: str, until: str, tries: int = 100) -> str:
    for _ in range(tries):
        text = web_server.get(url).text
        if until in text:
            return text
        time.sleep(0.1)
    raise AssertionError(f"{url} never showed {until!r}: {text[:500]}")


def test_import_from_the_sources_page(web_server: WebServer, tmp_path: Path) -> None:
    import io
    import json
    import re
    import zipfile

    example = Path(__file__).parent.parent / "docs" / "examples"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.write(example / "acme.tix.json", "acme.tix.json")
        z.write(example / "files" / "login-spec.md", "files/login-spec.md")
    upload = web_server.post(
        "/sources/upload",
        files={"file": ("acme.zip", archive.getvalue())},
        data={"adapter": "tix"},
    )
    assert upload.status_code == 200, upload.text
    upload_id = re.search(r"/sources/preview/([\w.-]+)", upload.text).group(1)
    preview = _poll(web_server, f"/sources/preview/{upload_id}", RESULT)
    assert "nothing written yet" in preview and 'hx-post="/sources/import/' in preview

    started = web_server.post(f"/sources/import/{upload_id}")
    job = re.search(r"/sources/imported/(\d+)", started.text).group(1)
    done = _poll(web_server, f"/sources/imported/{job}", RESULT)
    assert "1 file(s)" in done
    sources = web_server.get("/sources").text
    assert "Acme on GitHub" in sources and "acme.zip" in sources
    board = re.search(r'href="/b/(acme:[^"]+)"', sources).group(1)
    page = web_server.get(f"/b/{board}").text
    assert "Login fails on Safari" in page
    # Deep links (#list= / #card=) can name any list, archived ones included.
    lists = json.loads(
        re.search(r'id="board-lists">(.*?)</script>', page, re.DOTALL).group(1)
    )
    assert lists and all({"name", "closed"} <= set(v) for v in lists.values())
    assert 'id="focus-note"' in page

    again = web_server.post(
        "/sources/upload",
        files={"file": ("acme.zip", archive.getvalue())},
        data={"adapter": "tix"},
    )
    again_id = re.search(r"/sources/preview/([\w.-]+)", again.text).group(1)
    assert "would change nothing" in _poll(
        web_server, f"/sources/preview/{again_id}", RESULT
    )

    csv = web_server.post(
        "/sources/upload",
        files={
            "file": (
                "tasks.csv",
                (
                    Path(__file__).parent / "fixtures" / "adapters" / "tasks.csv"
                ).read_bytes(),
            )
        },
        data={"adapter": "csv", "options": "key=sheet"},
    )
    csv_id = re.search(r"/sources/preview/([\w.-]+)", csv.text).group(1)
    assert "row 5: due" in _poll(web_server, f"/sources/preview/{csv_id}", RESULT)

    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../../escape.txt", "no")
    refused = web_server.post(
        "/sources/upload",
        files={"file": ("evil.zip", evil.getvalue())},
        data={"adapter": "tix"},
    )
    assert refused.status_code == 400 and "outside the upload folder" in refused.text
    assert not (web_server.data_dir / "escape.txt").exists()
