"""TIX interchange: boards from other systems in and out."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from .. import query
from ..store import Store, SyncBusy
from .common import (
    REF_HELP,
    JsonOpt,
    console,
    emit,
    err,
    fail,
    managed_server,
    open_readonly,
    state,
)

tix_app = typer.Typer(
    no_args_is_help=True,
    help="TIX interchange: bring boards from other systems in (and out). "
    "See docs/INTERCHANGE.md.",
)


def _print_problems(problems: list) -> None:
    for p in problems:
        colour = "red" if p.level == "error" else "yellow"
        console.print(f"[{colour}]{p.level}[/{colour}] {p.pointer or '/'}: {p.message}")


@tix_app.command("validate")
def tix_validate(
    path: Annotated[Path, typer.Argument(help="A TIX document (*.tix.json).")],
    as_json: JsonOpt = False,
) -> None:
    """Check a document against the schema and its references (exit 1 on errors)."""
    from .. import interchange

    try:
        problems = interchange.check(interchange.load(path), path.parent)
    except interchange.InvalidDocument as exc:
        problems = exc.problems
    if as_json:
        emit(
            [
                {"level": p.level, "pointer": p.pointer, "message": p.message}
                for p in problems
            ],
            True,
        )
    elif problems:
        _print_problems(problems)
    else:
        console.print(f"{path}: valid {interchange.FORMAT}")
    if any(p.level == "error" for p in problems):
        raise typer.Exit(1)


@tix_app.command("import")
def tix_import(
    path: Annotated[
        Path, typer.Argument(help="A TIX document, or the input of --from.")
    ],
    from_: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Convert with this adapter first (see `interchange adapters`).",
        ),
    ] = None,
    option: Annotated[
        list[str] | None,
        typer.Option("--option", "-o", help="Adapter option key=value (repeatable)."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be added, changed and removed; write nothing.",
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Import boards into the store: validated, idempotent, one run per import."""
    from .. import interchange
    from ..interchange import importer

    config = state.config()
    try:
        doc, base_dir = _document(path, from_, option)
        with Store(config.db_path) as store:
            if dry_run:
                result = importer.import_document(
                    store, doc, config.data_dir, base_dir, dry_run=True
                )
            else:
                with store.sync_lock():
                    result = importer.import_document(
                        store, doc, config.data_dir, base_dir
                    )
    except interchange.InvalidDocument as exc:
        _print_problems(exc.problems)
        raise typer.Exit(1) from None
    except (
        SyncBusy,
        OSError,
        ValueError,
    ) as exc:  # includes AdapterError (a ValueError): named, not a traceback
        fail(str(exc))
        return
    if as_json:
        emit(result, True)
        return
    d = result["diff"]
    console.print(
        f"source [bold]{result['source']['key']}[/bold] ({result['source']['system']}): "
        f"{result['boards']} board(s)"
        + (" · dry run, nothing written" if dry_run else f" · run #{result['run']}")
    )
    for bucket in ("added", "changed", "removed"):
        if d[bucket]:
            console.print(
                f"  {bucket}: "
                + ", ".join(f"{n} {k}" for k, n in sorted(d[bucket].items()))
            )
    console.print(f"  unchanged: {sum(d['unchanged'].values())} object(s)")
    for w in result["warnings"]:
        console.print(f"  [yellow]{w}[/yellow]")
    if not dry_run:
        console.print(
            f"  wrote {result['versions_added']} version(s), {result['tombstones']} removal(s), "
            f"{result['files_copied']} file(s)"
        )


@tix_app.command("export")
def tix_export(
    board: Annotated[
        list[str] | None,
        typer.Option("--board", help=f"Board to export (repeatable): {REF_HELP}."),
    ] = None,
    workspace: Annotated[
        str | None, typer.Option(help="Every open board of this workspace id.")
    ] = None,
    out: Annotated[
        Path, typer.Option("-o", "--out", help="Output file ('-' for stdout).")
    ] = Path("-"),
    key: Annotated[
        str,
        typer.Option(
            help="source.key for the document (namespaces ids when imported)."
        ),
    ] = "export",
    mirror_only: Annotated[
        bool, typer.Option("--mirror-only", help="Leave out local edits.")
    ] = False,
    files: Annotated[
        bool,
        typer.Option(
            "--files/--no-files",
            help="Copy stored attachment files next to the document.",
        ),
    ] = True,
) -> None:
    """Export boards (from any source) as a TIX document."""
    from ..interchange import exporter

    conn = open_readonly()
    ids: list[str] = []
    for ref in board or []:
        ids += query.board_scope(conn, ref) or []
    if workspace:
        ids += [
            r[0]
            for r in conn.execute(
                "SELECT id FROM boards WHERE workspace_id = ? AND closed = 0 AND deleted = 0",
                (workspace,),
            )
        ]
    if not ids:
        fail("choose boards: --board (repeatable) or --workspace")
        return
    files_dir = out.parent if files and str(out) != "-" else None
    doc = exporter.export(
        conn,
        list(dict.fromkeys(ids)),
        key=key,
        local_edits=not mirror_only,
        files_dir=files_dir,
    )
    text = json.dumps(doc, indent=1, ensure_ascii=False)
    if str(out) == "-":
        print(text)
    else:
        out.write_text(text + "\n")
        cards = sum(len(b["cards"]) for b in doc["boards"])
        err.print(f"wrote {out}: {len(doc['boards'])} board(s), {cards} card(s)")


@tix_app.command("adapters")
def tix_adapters(as_json: JsonOpt = False) -> None:
    """Translators available to --from (built in, and from [interchange] adapters directories)."""
    from ..interchange import adapters

    found = adapters.all_adapters(state.config())
    emit(
        [
            {
                "name": a.name,
                "system": a.system,
                "input": a.input_help,
                "description": a.description,
                "options": ", ".join(f"{k}: {v}" for k, v in a.options.items()),
                "from": "built in"
                if a.__module__.startswith("treeeeeeeeeeeello.")
                else a.__module__,
            }
            for a in found.values()
        ],
        as_json,
        title="TIX adapters",
        columns=("name", "input", "description", "options"),
    )


@tix_app.command("convert")
def tix_convert(
    path: Annotated[
        Path, typer.Argument(help="The adapter's input: a file or a folder.")
    ],
    from_: Annotated[
        str, typer.Option("--from", help="Adapter (see `interchange adapters`).")
    ],
    option: Annotated[
        list[str] | None,
        typer.Option("--option", "-o", help="Adapter option key=value (repeatable)."),
    ] = None,
    out: Annotated[
        Path, typer.Option("--out", help="Output file ('-' for stdout).")
    ] = Path("-"),
) -> None:
    """Translate a source into a TIX document (validated before it is written)."""
    from .. import interchange
    from ..interchange.adapters import AdapterError

    try:
        doc, base_dir = _document(path, from_, option)
        problems = interchange.check(doc, base_dir)
    except (AdapterError, OSError, ValueError) as exc:
        fail(f"{from_}: {exc}")
        return
    _print_problems(problems)
    if any(p.level == "error" for p in problems):
        fail(
            "the adapter produced an invalid document (a bug in the adapter): nothing written"
        )
        return
    text = json.dumps(doc, indent=1, ensure_ascii=False)
    if str(out) == "-":
        print(text)
    else:
        out.write_text(text + "\n")
        cards = sum(len(b.get("cards", [])) for b in doc["boards"])
        err.print(
            f"wrote {out}: {len(doc['boards'])} board(s), {cards} card(s) from {from_}"
        )
    for warning in (doc.get("source", {}).get("x") or {}).get("warnings", []):
        err.print(f"[yellow]warning[/yellow] {warning}")


@tix_app.command("check")
def tix_check(
    adapter_name: Annotated[
        str, typer.Argument(help="Adapter to check (see `interchange adapters`).")
    ],
    path: Annotated[Path, typer.Argument(help="A real input for it.")],
    option: Annotated[
        list[str] | None,
        typer.Option("--option", "-o", help="Adapter option key=value (repeatable)."),
    ] = None,
    pages: Annotated[
        bool,
        typer.Option(
            "--pages/--no-pages",
            help="Also crawl every page of a server on the result.",
        ),
    ] = True,
    as_json: JsonOpt = False,
) -> None:
    """Conformance: convert, validate, deterministic, import, idempotent, rebuild, round trip, pages (exit 1 on failure)."""
    from .. import smoke as smoke_mod
    from ..interchange import adapters, conformance

    try:
        adapter = adapters.get(adapter_name, state.config())
    except ValueError as exc:
        fail(str(exc))
        return
    parsed = dict(o.split("=", 1) for o in option or [] if "=" in o)

    def crawl(data_dir: Path) -> list[str]:
        with managed_server(None, owner="interchange-check", data_dir=data_dir) as (
            url,
            _pid,
        ):
            summary = smoke_mod.crawl(url, max_pages=150).summary()
        return [f"{f['url']}: {f['problem']}" for f in summary["failures"]]

    result = conformance.run(adapter, path, parsed, pages=crawl if pages else None)
    if as_json:
        emit(
            {
                "ok": result.ok,
                "steps": [s.__dict__ for s in result.steps],
                "warnings": result.warnings,
            },
            True,
        )
    else:
        for s in result.steps:
            console.print(
                f"{'[green]✓[/green]' if s.ok else '[red]✗[/red]'} {s.name:<14} {s.detail}"
            )
        for w in result.warnings:
            console.print(f"[yellow]warning[/yellow] {w}")
        console.print(
            f"\n{adapter_name}: "
            + (
                "[green]conforms[/green]"
                if result.ok
                else "[red]does not conform[/red]"
            )
        )
    if not result.ok:
        raise typer.Exit(1)


ADAPTER_TEMPLATE = '''"""{title}: a TIX adapter (docs/INTERCHANGE.md).

Input: {input_help}. This starting point reads a JSON file shaped like
{name}.sample.json; change `convert` to read your source. Keep it deterministic
(ids from the source, never from row numbers or the clock) and side-effect free.

    treeeeeeeeeeeello interchange check {name} {sample}
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from treeeeeeeeeeeello.interchange.adapters import Adapter, AdapterError, iso_time, palette_color, slugify


class {cls}(Adapter):
    name = "{name}"
    system = "{name}"
    description = "{title} (edit me)"
    input_help = "{input_help}"
    options = {{"key": "source key (default: {name})"}}

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        self.check_options(options, self.options)
        data = json.loads(path.read_text())
        items = data.get("items")
        if not isinstance(items, list):
            raise AdapterError("expected an object with an 'items' list")
        statuses = list(dict.fromkeys(item.get("status") or "Open" for item in items))
        return {{
            "format": "tix/1",
            "source": self.source(options.get("key") or "{name}", "{name}", data.get("name") or "{title}"),
            "complete": True,
            "boards": [{{
                "id": data.get("id") or "main",
                "name": data.get("name") or "{title}",
                "lists": [{{"id": slugify(s), "name": s}} for s in statuses],
                "cards": [{{
                    "id": str(item["id"]),
                    "ref": str(item["id"]),
                    "name": item["title"],
                    "list": slugify(item.get("status") or "Open"),
                    **({{"description": item["notes"]}} if item.get("notes") else {{}}),
                    **({{"due": iso_time(item["due"])}} if iso_time(item.get("due")) else {{}}),
                }} for item in items],
            }}],
        }}
'''

ADAPTER_SAMPLE = {
    "id": "example",
    "name": "Example source",
    "items": [
        {
            "id": 1,
            "title": "Write the adapter",
            "status": "Doing",
            "notes": "Start from the scaffold.",
        },
        {
            "id": 2,
            "title": "Run the conformance check",
            "status": "To do",
            "due": "2026-12-01",
        },
        {"id": 3, "title": "Import for real", "status": "To do"},
    ],
}


@tix_app.command("new-adapter")
def tix_new_adapter(
    name: Annotated[str, typer.Argument(help="Adapter name, e.g. linear, jira-cloud.")],
    directory: Annotated[
        Path,
        typer.Option(
            "--dir", help="Where your adapters live (add it to [interchange] adapters)."
        ),
    ] = Path("adapters"),
    input_help: Annotated[
        str, typer.Option("--input", help="What the adapter reads, for --help texts.")
    ] = "a JSON export",
) -> None:
    """Scaffold a working adapter plus a sample input it converts (then: interchange check)."""
    import re as _re

    if not _re.fullmatch(r"[a-z][a-z0-9-]*", name):
        fail("names are lowercase letters, digits and dashes, starting with a letter")
        return
    module = directory / f"{name.replace('-', '_')}.py"
    sample = directory / f"{name}.sample.json"
    if module.exists() or sample.exists():
        fail(f"{module} or {sample} already exists: not overwriting")
        return
    directory.mkdir(parents=True, exist_ok=True)
    title = name.replace("-", " ").title()
    cls = "".join(part.title() for part in name.split("-")) + "Adapter"
    module.write_text(
        ADAPTER_TEMPLATE.format(
            name=name, title=title, cls=cls, input_help=input_help, sample=sample
        )
    )
    sample.write_text(json.dumps(ADAPTER_SAMPLE, indent=2) + "\n")
    registered = directory.resolve() in state.config().adapter_dirs
    console.print(f"wrote {module} and {sample}")
    if not registered:
        console.print(
            f'next: add it to your config so --from {name} finds it:\n\n  [interchange]\n  adapters = ["{directory}"]\n'
        )
    console.print(f"then: treeeeeeeeeeeello interchange check {name} {sample}")


def _document(
    path: Path, adapter_name: str | None, options: list[str] | None
) -> tuple[dict, Path]:
    """(TIX document, folder its relative file paths resolve against)."""
    from .. import interchange

    if adapter_name is None:
        return interchange.load(path), path.parent
    from ..interchange import adapters

    adapter = adapters.get(adapter_name, state.config())
    parsed = dict(o.split("=", 1) for o in options or [] if "=" in o)
    return adapter.convert(path, parsed), (path if path.is_dir() else path.parent)


def register(app: typer.Typer) -> None:
    app.add_typer(tix_app, name="interchange")
