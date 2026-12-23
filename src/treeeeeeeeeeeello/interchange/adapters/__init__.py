"""Adapters: translators from other systems into TIX documents (docs/INTERCHANGE.md).

An adapter is a class with a `convert(path, options)` that returns a TIX document.
The contract:
- deterministic: the same input gives the same document, with ids stable across runs;
- no side effects: it reads, the importer writes;
- honest: what it can't map goes under "x" or is left out, never guessed.

Built-ins live in this package. Your own go in any directory listed under
[interchange] adapters in the config: every *.py file there is loaded, and every
Adapter subclass in it is registered under its `name`.
"""

from __future__ import annotations

import colorsys
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any, ClassVar

from ...config import AppConfig


class AdapterError(ValueError):
    pass


class Adapter:
    name: ClassVar[str] = ""
    system: ClassVar[str] = ""
    description: ClassVar[str] = ""
    # option → help ("key=value" on the command line: -o key=value)
    options: ClassVar[dict[str, str]] = {}
    input_help: ClassVar[str] = "a file"

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        raise NotImplementedError

    # --- helpers adapters share -------------------------------------------------

    @staticmethod
    def source(
        key: str, system: str, name: str | None = None, url: str | None = None
    ) -> dict[str, Any]:
        out: dict[str, Any] = {"key": key, "system": system}
        if name:
            out["name"] = name
        if url:
            out["url"] = url
        return out

    @staticmethod
    def check_options(given: dict[str, str], known: dict[str, str]) -> None:
        unknown = set(given) - set(known)
        if unknown:
            raise AdapterError(
                f"unknown option(s) {sorted(unknown)}; this adapter takes: "
                + (", ".join(f"{k} ({v})" for k, v in known.items()) or "none")
            )


def slugify(text: str) -> str:
    """A readable, stable id from a name (for sources whose objects have no id)."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "_"


ISO = re.compile(
    r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$"
)
DATE_FORMATS = (
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%d.%m.%Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%b/%y %I:%M %p",
)


def iso_time(value: str | None) -> str | None:
    """A date or time as ISO 8601, from the formats spreadsheets and exports use;
    None when it can't be read (callers record a warning rather than guess)."""
    from datetime import datetime

    text = (value or "").strip()
    if not text:
        return None
    if ISO.match(text):
        return text
    for fmt in DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.strftime(
            "%Y-%m-%dT%H:%M:%S" if parsed.hour or parsed.minute else "%Y-%m-%d"
        )
    return None


PALETTE = {  # hue (degrees) of each board colour; nearest wins
    "red": 0,
    "orange": 30,
    "yellow": 55,
    "lime": 90,
    "green": 130,
    "sky": 185,
    "blue": 212,
    "purple": 275,
    "pink": 325,
}


def palette_color(hex_color: str | None) -> str | None:
    """A board colour name for any hex colour (GitHub/Jira label colours)."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", hex_color or "")
    if not m:
        return None
    r, g, b = (int(m.group(1)[i : i + 2], 16) / 255 for i in (0, 2, 4))
    h, lightness, s = colorsys.rgb_to_hls(r, g, b)
    if s < 0.15 or lightness < 0.12:
        return "black"
    hue = h * 360
    return min(
        PALETTE,
        key=lambda name: min(abs(hue - PALETTE[name]), 360 - abs(hue - PALETTE[name])),
    )


def builtins() -> dict[str, type[Adapter]]:
    from .csv_tasks import CsvTasks
    from .github import GitHubIssues
    from .markdown import MarkdownTasks
    from .trello_json import TrelloExport

    return {a.name: a for a in (CsvTasks, MarkdownTasks, GitHubIssues, TrelloExport)}


def discover(directories: tuple[Path, ...]) -> dict[str, type[Adapter]]:
    """Adapter classes defined in *.py files of these directories."""
    found: dict[str, type[Adapter]] = {}
    for directory in directories:
        for file in sorted(Path(directory).glob("*.py")):
            module_name = f"tix_adapter_{file.stem}"
            spec = importlib.util.spec_from_file_location(module_name, file)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception as exc:
                raise AdapterError(
                    f"could not load adapter file {file}: {type(exc).__name__}: {exc}"
                ) from exc
            for value in vars(module).values():
                if (
                    isinstance(value, type)
                    and issubclass(value, Adapter)
                    and value is not Adapter
                    and value.name
                ):
                    found[value.name] = value
    return found


def all_adapters(config: AppConfig | None = None) -> dict[str, type[Adapter]]:
    return builtins() | discover(config.adapter_dirs if config else ())


def get(name: str, config: AppConfig | None = None) -> Adapter:
    adapters = all_adapters(config)
    if name not in adapters:
        raise AdapterError(
            f"no adapter {name!r}; available: {', '.join(sorted(adapters))}"
        )
    return adapters[name]()


def describe(config: AppConfig | None = None) -> list[dict[str, Any]]:
    """Every available adapter as plain data: name, system, what it reads, its
    options ({option: help}), and where it comes from."""
    return [
        {
            "name": a.name,
            "system": a.system,
            "input": a.input_help,
            "description": a.description,
            "options": dict(a.options),
            "from": "built in"
            if a.__module__.startswith("treeeeeeeeeeeello.")
            else a.__module__,
        }
        for a in all_adapters(config).values()
    ]
