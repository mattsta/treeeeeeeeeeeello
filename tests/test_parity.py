"""One registry, two front ends: every operator action is on /ops and in `ops list`."""

from __future__ import annotations

import json

from treeeeeeeeeeeello import operations
from treeeeeeeeeeeello.config import load_config

from .conftest import WebServer, cli


def test_every_operation_is_reachable_from_both_sides(web_server: WebServer) -> None:
    config = load_config(web_server.config, web_server.data_dir)
    names = set(operations.operations(operations.OperationContext(config)))
    assert {"doctor", "backup", "checkpoint", "rebuild"} <= names
    page = web_server.get("/ops").text
    assert not [n for n in names if f'hx-post="/ops/{n}"' not in page]
    options = {"config": web_server.config, "data_dir": web_server.data_dir}
    listed = json.loads(cli("ops", "list", "--json", **options).stdout)
    assert {o["name"] for o in listed} == names
    done = cli("ops", "run", "checkpoint", "--json", **options)
    assert done.returncode == 0 and json.loads(done.stdout)["busy"] == 0
    assert cli("ops", "run", "nope", **options).returncode == 1
