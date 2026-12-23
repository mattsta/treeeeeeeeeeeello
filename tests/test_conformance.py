"""The conformance check catches what adapters get wrong; the scaffold starts out conforming."""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
from pathlib import Path

from treeeeeeeeeeeello.interchange import conformance
from treeeeeeeeeeeello.interchange.adapters import Adapter

FIXTURES = Path(__file__).parent / "fixtures" / "adapters"
COUNTER = itertools.count()


class Clocky(Adapter):
    """Ids from a counter: different every conversion."""

    name = "clocky"

    def convert(self, path, options):
        n = next(COUNTER)
        return {
            "format": "tix/1",
            "source": {"key": "clocky", "system": "test"},
            "complete": True,
            "boards": [
                {
                    "id": "b",
                    "name": "B",
                    "lists": [{"id": "l", "name": "L"}],
                    "cards": [{"id": f"card-{n}", "name": "a card", "list": "l"}],
                }
            ],
        }


class Sloppy(Adapter):
    """References a list it never defines."""

    name = "sloppy"

    def convert(self, path, options):
        return {
            "format": "tix/1",
            "source": {"key": "sloppy", "system": "test"},
            "boards": [
                {
                    "id": "b",
                    "name": "B",
                    "cards": [{"id": "c", "name": "x", "list": "missing"}],
                }
            ],
        }


def steps(result: conformance.Result) -> dict[str, bool]:
    return {s.name: s.ok for s in result.steps}


def test_a_good_adapter_conforms(tmp_path: Path) -> None:
    from treeeeeeeeeeeello.interchange import adapters

    result = conformance.run(
        adapters.get("trello-json"),
        FIXTURES / "trello-board.json",
        {},
        workdir=tmp_path,
    )
    assert result.ok, [(s.name, s.detail) for s in result.steps]
    assert list(steps(result)) == [
        "convert",
        "valid",
        "deterministic",
        "import",
        "idempotent",
        "rebuild",
        "round trip",
    ]


def test_unstable_ids_are_caught(tmp_path: Path) -> None:
    result = conformance.run(Clocky(), FIXTURES / "tasks.csv", {}, workdir=tmp_path)
    assert steps(result)["deterministic"] is False and not result.ok


def test_invalid_documents_stop_early(tmp_path: Path) -> None:
    result = conformance.run(Sloppy(), FIXTURES / "tasks.csv", {}, workdir=tmp_path)
    assert steps(result) == {"convert": True, "valid": False}
    assert "no list 'missing' on this board" in result.steps[1].detail


def test_scaffolded_adapter_conforms_through_the_cli(tmp_path: Path) -> None:
    (tmp_path / "workspaces.config.toml").write_text(
        '[settings]\ndata_dir = "data"\n\n[interchange]\nadapters = ["adapters"]\n'
    )

    def cli(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "treeeeeeeeeeeello",
                "--config",
                "workspaces.config.toml",
                *args,
            ],
            cwd=tmp_path,
            capture_output=True,
            check=False,
            text=True,
            timeout=120,
        )

    made = cli("interchange", "new-adapter", "acme-tracker")
    assert made.returncode == 0, made.stderr
    assert (tmp_path / "adapters" / "acme_tracker.py").exists()
    assert (
        cli("interchange", "new-adapter", "acme-tracker").returncode != 0
    )  # never overwrites
    checked = cli(
        "interchange",
        "check",
        "acme-tracker",
        "adapters/acme-tracker.sample.json",
        "--no-pages",
        "--json",
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert json.loads(checked.stdout)["ok"] is True
