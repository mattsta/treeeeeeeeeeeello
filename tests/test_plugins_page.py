"""Plugins on the web: listed with their parameters, run over a scope as a job."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from treeeeeeeeeeeello.plugins import runner, scoped
from treeeeeeeeeeeello.plugins.base import PluginError

from .test_synth_powers import World


@pytest.fixture
def world(tmp_path: Path):
    w = World(tmp_path)
    yield w
    w.conn.close()


def finished(web, page: str):
    """Follow the progress fragment to its end, as the page does."""
    url = page.split('hx-get="')[1].split('"')[0] if 'hx-get="' in page else None
    for _ in range(100):
        if url is None:
            break
        response = web.get(url)
        if "HX-Redirect" in response.headers or "hx-get" not in response.text:
            return response
        time.sleep(0.1)
    raise AssertionError(f"no end: {page}")


def test_run_from_the_page_opens_the_recorded_run(world: World) -> None:
    web = world.web()
    page = web.get("/plugins").text
    # The progress fragment polls by itself, so it must land outside the form (htmx
    # would otherwise hand it the form's own target).
    before = page.split('<div id="plugin-job-1"></div>')[0]
    assert "</form>" in before.rsplit("<form", 1)[1]
    assert 'name="param:days"' in page and "needs a chat model" in page
    form = {"param:days": "50", "board": "b1", "status": "open"}
    done = finished(web, web.post("/plugins/stale/run", data=form).text)
    run = runner.runs(world.conn, 1)[0]
    assert done.headers["HX-Redirect"] == f"/runs/{run['id']}"
    assert (run["plugin"], run["cards_in"], run["rows_out"]) == ("stale", 5, 3)
    assert "card c3" in web.get(f"/runs/{run['id']}").text
    rows = world.json("plugins", "run", "stale", "-p", "days=50", "--board", "Alpha")
    assert len(rows) == 3  # the terminal finds the same cards


def test_mistakes_are_answered_before_anything_runs(world: World) -> None:
    web = world.web()
    before = len(runner.runs(world.conn))
    for name, form, status in (
        ("stale", {"param:days": "soon"}, 400),
        ("stale", {"param:dayz": "3"}, 400),
        ("has", {}, 400),  # a required parameter
        ("stale", {"status": "lost"}, 400),
        ("stale", {"board": "nowhere"}, 404),
        ("nope", {}, 404),
    ):
        assert web.post(f"/plugins/{name}/run", data=form).status_code == status
    assert len(runner.runs(world.conn)) == before


def test_a_failing_run_shows_its_error(world: World) -> None:
    web = world.web()
    page = web.post("/plugins/has/run", data={"param:any": "wings"}).text
    assert "unknown features" in finished(web, page).text


def test_read_only_lists_without_running(world: World) -> None:
    web = world.web(read_only=True)
    page = web.get("/plugins").text
    assert "stale" in page and "/run" not in page.replace("/runs", "")
    assert web.post("/plugins/stale/run").status_code == 403


def test_parameters_are_read_by_type() -> None:
    parse = scoped.parse_params
    text = parse(runner.get("text"), {"any": "a, b c", "regex": "[x]", "all": ""})
    assert (text["any"], text["regex"], text["all"]) == (["a", "b c"], "[x]", [])
    weights = parse(runner.get("priority.v1"), {"weights": "{ due = 3 }"})["weights"]
    assert weights == {"due": 3}
    table = parse(runner.get("llm.categorize"), {"categories": '{ a = "x", b = "y" }'})
    assert table["categories"] == {"a": "x", "b": "y"}
    with pytest.raises(PluginError, match="must be a number"):
        parse(runner.get("stale"), {"days": "true"})
    for plugin in scoped.described():  # every shown default reads back as itself
        for p in plugin["params"]:
            if p["default"] not in (None, "", []) and not p["required"]:
                given = {p["name"]: p["example"]}
                try:
                    back = parse(runner.get(plugin["name"]), given)
                except PluginError as exc:
                    assert "missing required" in str(exc)
                    continue
                assert back[p["name"]] == p["default"]
