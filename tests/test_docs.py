"""The documentation is right: links lead somewhere, example commands exist with the
options shown, the generated reference is current, and every setting is described."""

from __future__ import annotations

import ast
import re
import shlex
import sys
import tomllib
from dataclasses import fields
from importlib.metadata import EntryPoint
from pathlib import Path
from types import ModuleType

import pytest

from treeeeeeeeeeeello import config, reference
from treeeeeeeeeeeello.embedding.profiles import EmbeddingProfile
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.plugins import cards as plugin_cards
from treeeeeeeeeeeello.plugins import runner
from treeeeeeeeeeeello.store import Store

from .test_report import seed

ROOT = Path(__file__).parent.parent
DOCS = [ROOT / "README.md"] + [
    ROOT / "docs" / f"{name}.md"
    for name in (
        "TOUR",
        "USING",
        "BOARDS",
        "MODELS",
        "OPERATIONS",
        "CONFIGURATION",
        "REFERENCE",
        "ARCHITECTURE",
        "LIVE",
        "INTERCHANGE",
        "DEVELOPMENT",
    )
]
GUIDES = [d for d in DOCS if d.stem != "REFERENCE"]
COMMANDS = {path: command for path, command in reference.commands()}
GLOBAL = {"--config", "--data-dir", "--env-file"}


def name(path: Path) -> str:
    return path.stem


def anchors(path: Path) -> set[str]:
    """The anchors GitHub gives a document's headings."""
    text = re.sub(r"^```.*?^```", "", path.read_text(), flags=re.MULTILINE | re.DOTALL)
    found = set()
    for heading in re.findall(r"^#+ (.+)$", text, flags=re.MULTILINE):
        slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        found.add(slug)
    return found


@pytest.mark.parametrize("doc", DOCS, ids=name)
def test_links_lead_somewhere(doc: Path) -> None:
    text = re.sub(r"^```.*?^```", "", doc.read_text(), flags=re.MULTILINE | re.DOTALL)
    broken = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if target.startswith(("http://", "https://")):
            continue
        file, _, anchor = target.partition("#")
        path = (doc.parent / file).resolve() if file else doc
        if not path.exists() or (anchor and anchor not in anchors(path)):
            broken.append(target)
    assert not broken


def examples(doc: Path) -> list[str]:
    """Every shell line that runs the program, continuation lines joined."""
    found = []
    for block in re.findall(
        r"^ *```sh\n(.*?)^ *```", doc.read_text(), re.MULTILINE | re.DOTALL
    ):
        for line in block.replace("\\\n", " ").splitlines():
            for part in re.split(r"\s\|\s|&&", line):
                if "treeeeeeeeeeeello " in part and "uv run" in part:
                    found.append(part.strip())
    return found


@pytest.mark.parametrize("doc", GUIDES, ids=name)
def test_example_commands_exist(doc: Path) -> None:
    wrong = []
    for line in examples(doc):
        words = shlex.split(line, comments=True)
        words = words[words.index("treeeeeeeeeeeello") + 1 :]
        while words and words[0] in GLOBAL:
            words = words[2:]
        path = next(
            (tuple(words[:n]) for n in (3, 2, 1) if tuple(words[:n]) in COMMANDS), None
        )
        if path is None:
            wrong.append(f"{line}: no such command")
            continue
        known = {o for p in COMMANDS[path].params for o in [*p.opts, *p.secondary_opts]}
        used = {w.split("=")[0] for w in words if re.match(r"--?[a-z]", w)}
        if unknown := used - known:
            wrong.append(f"{line}: no option {sorted(unknown)}")
    assert not wrong


def test_the_checks_above_look_at_something() -> None:
    assert sum(len(examples(d)) for d in GUIDES) > 100
    assert ("synth", "topic", "merge") in COMMANDS


def test_reference_is_current() -> None:
    written = (ROOT / "docs" / "REFERENCE.md").read_text()
    assert written == reference.build(), "run `treeeeeeeeeeeello reference --write`"


def test_everything_has_a_description() -> None:
    assert not [p for p, c in COMMANDS.items() if not (c.help or "").strip()]
    assert not [(m, p) for _, m, p, text in reference.routes() if not text]


def test_every_setting_is_documented() -> None:
    text = (ROOT / "docs" / "CONFIGURATION.md").read_text()
    keys = {f.name for f in fields(config.ModelConfig)} - {"embed_model", "server"}
    keys |= {f.name for f in fields(config.ChatServerConfig)}
    keys |= {f.name for f in fields(config.WorkspaceConfig)} - {"name", "outside"}
    keys |= {f.name for f in fields(EmbeddingProfile)} - {"name", "data_dir"}
    keys |= set(config.SERVER_DEFAULTS)
    keys |= {"data_dir", "other_boards", "adapters", "default"}
    keys |= {"sync_every_hours", "backup_every_hours", "backup_keep"}
    assert not [k for k in sorted(keys) if f"`{k}`" not in text]


def test_toml_and_python_examples_parse() -> None:
    for doc in GUIDES:
        for kind, block in re.findall(
            r"^```(toml|python)\n(.*?)^```", doc.read_text(), re.MULTILINE | re.DOTALL
        ):
            if kind == "toml":
                tomllib.loads(block)
            else:
                ast.parse(block)


def test_architecture_names_every_table() -> None:
    text = (ROOT / "docs" / "ARCHITECTURE.md").read_text()
    package = ROOT / "src" / "treeeeeeeeeeeello"
    missing = []
    for file in ("schema.sql", "plugins/schema.sql", "local_schema.sql"):
        for table in re.findall(
            r"CREATE (?:TABLE|VIEW)(?: IF NOT EXISTS)? (\w+)",
            (package / file).read_text(),
        ):
            if not re.search(rf"\b{table}\b", text):
                missing.append(table)
    assert not missing


def test_the_documented_plugin_works(tmp_path: Path, monkeypatch) -> None:
    """The example in BOARDS.md, registered as a class the way it says."""
    text = (ROOT / "docs" / "BOARDS.md").read_text()
    module = ModuleType("my_package")
    monkeypatch.setitem(sys.modules, "my_package", module)
    example = re.search(r"```python\n(.*?)```", text, re.DOTALL)
    assert example
    exec(example.group(1), module.__dict__)  # noqa: S102 - our own documentation
    entry = EntryPoint("questions", "my_package:Questions", runner.ENTRY_POINT_GROUP)
    monkeypatch.setattr(runner, "entry_points", lambda group: [entry])
    conn = Store(tmp_path / "store.sqlite3").conn
    LocalLayer(conn, actor="test")
    seed(conn)
    LocalLayer(conn, actor="test").update("card", "c1", name="why?")
    _, results = runner.run(
        conn, runner.get("questions"), {}, plugin_cards.load(conn), {}
    )
    assert [(r.card_id, r.reason) for r in results] == [
        ("c1", "its title is a question")
    ]
