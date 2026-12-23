"""docs/REFERENCE.md, generated from the code: every command with its options, and
every address of the web UI. `treeeeeeeeeeeello reference --write` rewrites it; a test
fails when it no longer matches."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import typer

HERE = Path(__file__).parent
HEADER = """\
# Reference

Every command and every web address. Generated from the code by
`uv run treeeeeeeeeeeello reference --write`: edit the help texts, not this file.
The guides explain how to use them together: [USING](USING.md),
[BOARDS](BOARDS.md), [MODELS](MODELS.md), [OPERATIONS](OPERATIONS.md).
"""


def commands(
    command: Any = None, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any]]:
    """(path, command) for every command that does something, in `--help` order."""
    if command is None:
        from .cli import app

        command = typer.main.get_command(app)
    children = getattr(command, "commands", None)
    if children is None:
        yield path, command
        return
    for name, child in children.items():
        yield from commands(child, (*path, name))


def options(command: Any) -> list[tuple[str, str]]:
    """(how to write it, what it does) for each argument and option."""
    found = []
    for p in command.params:
        help_text = " ".join((getattr(p, "help", None) or "").split())
        if p.param_type_name == "argument":
            name = (p.metavar or p.name).upper().strip("[]")
            written = name if p.required else f"[{name}]"
            written += "…" if p.nargs == -1 else ""
        elif p.name == "help" or p.hidden:
            continue
        else:
            written = ", ".join([*p.opts, *p.secondary_opts])
            if not (p.is_flag or p.count):
                written += f" {(p.metavar or p.type.name).upper().strip('<>')}"
            default = p.default
            if not p.is_flag and isinstance(default, (str, int, float, Path)):
                help_text += f" (default: {default})" if str(default) else ""
        found.append((written, help_text.strip()))
    return found


def routes() -> Iterator[tuple[str, str, str, str]]:
    """(area, method, path, description) for every route, read from the source."""
    for file in sorted((HERE / "web" / "routes").glob("*.py")):
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for d in node.decorator_list:
                if (
                    isinstance(d, ast.Call)
                    and isinstance(d.func, ast.Attribute)
                    and isinstance(d.func.value, ast.Name)
                    and d.func.value.id == "app"
                    and isinstance(d.args[0], ast.Constant)
                ):
                    method = d.func.attr.upper()
                    text = (ast.get_docstring(node) or "").split("\n\n")[0]
                    yield file.stem, method, d.args[0].value, " ".join(text.split())


def _escape(text: str) -> str:
    """Text as a Markdown formatter leaves it, so formatting the file changes nothing."""
    return re.sub(r"(?<!\\)(\*)(?![^`]*`(?:[^`]*`[^`]*`)*[^`]*$)", r"\\\1", text)


def _table(rows: list[tuple[str, ...]]) -> str:
    """An aligned Markdown table; the first row is the heading."""
    rows = [tuple(re.sub(r"(?<!\\)\|", r"\\|", c) for c in row) for row in rows]
    widths = [max(3, *(len(r[i]) for r in rows)) for i in range(len(rows[0]))]
    lines = [
        "| " + " | ".join(c.ljust(w) for c, w in zip(row, widths)) + " |"
        for row in rows
    ]
    lines.insert(1, "| " + " | ".join("-" * w for w in widths) + " |")
    return "\n".join(lines)


def build() -> str:
    out = [HEADER, "## Commands\n"]
    out.append(
        "Before the command: `--config FILE`, `--data-dir DIR`, `--env-file FILE`"
        " (see [CONFIGURATION](CONFIGURATION.md)).\n"
    )
    group = None
    for path, command in commands():
        if path[0] != group:
            group = path[0]
            if len(path) > 1:
                out.append(f"### {group}\n")
        text = " ".join((command.help or "").split())
        level = "####" if len(path) > 1 else "###"
        rows = options(command)
        arguments = [a for a, _ in rows if not a.startswith("-")]
        usage = " ".join(["treeeeeeeeeeeello", *path, *arguments])
        out.append(f"{level} `{' '.join(path)}`\n\n{text}\n\n`{usage}`\n")
        rows = [(a, b) for a, b in rows if b or a.startswith("-")]
        if rows:
            out.append(
                "\n".join(
                    f"- `{a}`" + (f": {_escape(b)}" if b else "") for a, b in rows
                )
            )
            out.append("")
    out.append("## Web addresses\n")
    areas: dict[str, list[tuple[str, ...]]] = {}
    for name, method, path, text in routes():
        table = areas.setdefault(name, [("", "Address", "What it does")])
        table.append((method, f"`{path}`", _escape(text)))
    for name, table in areas.items():
        out.append(f"### {name}\n\n{_table(table)}\n")
    return "\n".join(out).rstrip() + "\n"
