"""Bulk steps, undo, ticking and placing cards: the shared logic and its commands."""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from treeeeeeeeeeeello import bulk
from treeeeeeeeeeeello.cli import app
from treeeeeeeeeeeello.commands.local import op_ranges, parse_op_ranges
from treeeeeeeeeeeello.config import AppConfig
from treeeeeeeeeeeello.local import LocalError, LocalLayer, LocalNotFound
from treeeeeeeeeeeello.store import Store

from .test_report import seed

Run = Callable[..., Result]


@pytest.fixture
def layer(tmp_path: Path) -> LocalLayer:
    store = Store(AppConfig(path=None, data_dir=tmp_path / "data").db_path)
    layer = LocalLayer(store.conn, actor="test")
    seed(store.conn)
    return layer


@pytest.fixture
def run(layer: LocalLayer, tmp_path: Path) -> Run:
    def invoke(*args: str, input: str | None = None) -> Result:
        return CliRunner().invoke(
            app, ["--data-dir", str(tmp_path / "data"), *args], input=input
        )

    return invoke


def closed(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM eff_cards WHERE closed = 1")}


def op_count(layer: LocalLayer) -> int:
    return layer.conn.execute("SELECT count(*) FROM local_ops").fetchone()[0]


def in_list(layer: LocalLayer, list_id: str) -> list[str]:
    return [
        r[0]
        for r in layer.conn.execute(
            "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0 ORDER BY pos",
            (list_id,),
        )
    ]


# --- shared logic ----------------------------------------------------------------


def test_steps_skip_with_reasons_and_undo_once(layer: LocalLayer) -> None:
    def busy(card_id: str) -> None:
        if card_id == "c2":
            raise LocalError("someone is editing it")

    result = bulk.run(layer, "archive", ["c1", "c2", "c7", "nope", "c1"], check=busy)
    assert [d["card"] for d in result["done"]] == ["c1"]
    assert {s["card"]: s["reason"] for s in result["skipped"]} == {
        "c2": "someone is editing it",
        "c7": "already archived",
        "nope": "no card 'nope'",
    }
    assert bulk.undo(layer, result["ops"])["reverted"] == result["ops"]
    again = bulk.undo(layer, result["ops"])
    assert not again["reverted"] and "already reverted" in again["skipped"][0]["reason"]
    assert closed(layer.conn) == {"c7"}


def test_a_dry_run_writes_nothing(layer: LocalLayer) -> None:
    result = bulk.run(layer, "move", ["c3", "c6", "c1"], list_id="l1", dry_run=True)
    assert result["done"] == [{"card": "c3", "op": None}] and result["ops"] == []
    assert len(result["skipped"]) == 2 and op_count(layer) == 0


def test_impossible_steps_are_refused(layer: LocalLayer) -> None:
    for step, options in (("explode", {}), ("note", {"text": " "}), ("move", {})):
        with pytest.raises(LocalError):
            bulk.run(layer, step, ["c1"], **options)
    with pytest.raises(LocalNotFound):
        bulk.run(layer, "move", ["c1"], list_id="nope")
    assert op_count(layer) == 0


def test_cards_are_placed_where_asked(layer: LocalLayer) -> None:
    for card in ("c3", "c4", "c5"):
        layer.place_card(card, "l2")
    assert in_list(layer, "l2") == ["c3", "c4", "c5"]
    layer.place_card("c5", "l2", 1)
    assert in_list(layer, "l2") == ["c5", "c3", "c4"]
    layer.place_card("c5", "l2", 2)
    assert in_list(layer, "l2") == ["c3", "c5", "c4"]
    layer.place_card("c1", "l2", 99)
    assert in_list(layer, "l2") == ["c3", "c5", "c4", "c1"]


def test_op_ranges_round_trip() -> None:
    assert op_ranges([9, 4, 5, 6]) == ["4-6", "9"]
    assert parse_op_ranges(["4-6", "9"]) == [4, 5, 6, 9]
    for bad in ("x", "4-", "-4", "4-x"):
        with pytest.raises(LocalError):
            parse_op_ranges([bad])


# --- commands --------------------------------------------------------------------


def test_bulk_asks_then_prints_a_working_undo(run: Run, layer: LocalLayer) -> None:
    declined = run("local", "bulk", "archive", "--list", "Someday", input="n\n")
    assert declined.exit_code == 1 and "archive 3 card(s)?" in declined.output
    assert closed(layer.conn) == {"c7"}
    accepted = run("local", "bulk", "archive", "--list", "Someday", input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert closed(layer.conn) == {"c3", "c4", "c5", "c7"}
    line = next(x for x in accepted.stdout.splitlines() if x.startswith("undo: "))
    command = shlex.split(line.removeprefix("undo: "))
    assert command[0] == "treeeeeeeeeeeello"
    undone = CliRunner().invoke(app, command[1:])
    assert undone.exit_code == 0 and "reverted 3 op(s)" in undone.output
    assert closed(layer.conn) == {"c7"}
    assert CliRunner().invoke(app, command[1:]).exit_code == 1


def test_bulk_takes_cards_from_a_pipe(run: Run, layer: LocalLayer) -> None:
    listed = run("cards", "--board", "Alpha", "--list", "Doing", "--json").stdout
    refused = run("local", "bulk", "note", "-", "--text", "hi", input=listed)
    assert refused.exit_code == 1 and "--yes" in refused.output
    noted = run(
        "local", "bulk", "note", "-", "--text", "hi", "--yes", "--json", input=listed
    )
    assert [d["card"] for d in json.loads(noted.stdout)["done"]] == ["c1", "c2"]
    lines = run(
        "local", "bulk", "archive", "-", "c5", "--yes", input="C1xx\n\ncard c2\n"
    )
    assert lines.exit_code == 0, lines.output
    assert closed(layer.conn) == {"c1", "c2", "c5", "c7"}


def test_bulk_move_and_unarchive(run: Run, layer: LocalLayer) -> None:
    moved = run("local", "bulk", "move", "c1", "c6", "--to", "l2", "--yes")
    assert moved.exit_code == 0 and "on another board" in moved.output
    assert layer.card("c1")["list_id"] == "l2"
    opened = run("local", "bulk", "unarchive", "--board", "Beta", "--yes")
    assert opened.exit_code == 0 and not closed(layer.conn)


def test_bulk_dry_run_lists_and_changes_nothing(run: Run, layer: LocalLayer) -> None:
    result = run("local", "bulk", "archive", "--board", "Beta", "--dry-run")
    assert result.exit_code == 0 and "card c6" in result.output
    assert op_count(layer) == 0


@pytest.mark.parametrize(
    "args",
    [
        ("archive",),  # never "every card" by omission
        ("archive", "c1", "--board", "Beta"),
        ("archive", "c1", "no-such-card"),
        ("archive", "c1", "--to", "l2"),
        ("archive", "--limit", "3"),
        ("explode", "c1"),
        ("note", "c1"),
        ("archive", "c7"),
        ("archive", "--status", "nope"),
    ],
)
def test_bulk_refuses_unclear_requests(
    run: Run, layer: LocalLayer, args: tuple[str, ...]
) -> None:
    result = run("local", "bulk", *args, "--yes")
    assert result.exit_code == 1, result.output
    assert not isinstance(result.exception, LookupError | ValueError)
    assert op_count(layer) == 0


def test_tick_and_untick(run: Run, layer: LocalLayer) -> None:
    def state(item: str) -> str:
        return layer.find_check_item(item)["state"]

    assert run("local", "tick", "i2").exit_code == 0 and state("i2") == "complete"
    assert run("local", "untick", "A", "--card", "C1xx").exit_code == 0
    assert state("i1") == "incomplete"
    before = op_count(layer)
    again = run("local", "tick", "i2")
    assert again.exit_code == 0 and "already ticked" in again.output
    assert op_count(layer) == before
    assert run("local", "tick", "a").exit_code == 1  # a name needs its card
    layer.conn.execute("UPDATE check_items SET name = 'a' WHERE id = 'i3'")
    layer.conn.commit()
    ambiguous = run("local", "tick", "a", "--card", "c1")
    assert ambiguous.exit_code == 1 and "i3" in ambiguous.output


def test_edit_places_a_card(run: Run, layer: LocalLayer) -> None:
    assert run("local", "edit", "c1", "--list", "Someday").exit_code == 0
    assert in_list(layer, "l2")[-1] == "c1"
    assert run("local", "edit", "c1", "--position", "1").exit_code == 0
    assert in_list(layer, "l2")[0] == "c1"
