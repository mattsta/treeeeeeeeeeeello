# Working on the code

How it is built and why is in [ARCHITECTURE](ARCHITECTURE.md). This page is the
practical part.

## Getting started

```sh
uv sync
uv run treeeeeeeeeeeello demo data/sandbox      # the made-up colony; its text is in demo/cards/
uv run treeeeeeeeeeeello --data-dir data/sandbox serve --reload
```

Never develop against your real store. `backup data/sandbox` makes a realistic copy.
`demo --check` checks the colony's own files after you edit them.

The pictures in [the tour](TOUR.md) are of the demo, 1440 pixels wide at double density,
as WebP. When a page changes visibly, take its picture again; never of real boards.

## Checks

```sh
uv run pytest                                # everything
uv run pytest tests/test_live.py             # one area
uv run ruff check --fix && uv run ruff format
uv run treeeeeeeeeeeello reference --write   # after changing a command or a route
uv run treeeeeeeeeeeello smoke               # open every kind of page of a real store
```

Use the ruff in the project (`uv run ruff`), not one installed elsewhere: another version
has other rules. To bring every dependency up to date, ruff included:

```sh
uv lock --upgrade && uv sync
uv run pytest
```

The browser libraries are pinned in `web/static/vendor/VERSIONS.txt` and `web/runner.py`,
the packages for `embed audit` in `embedding/reference.py`. Run `embed audit` after
changing those.

The slowest tests start real servers. To save time, run `tests/test_live.py`,
`tests/test_web_server.py` with `tests/test_operations.py`, and the rest in three
terminals; they don't interfere.

Tests start real processes through the same registry as the app, isolated per session,
on free ports and in temporary folders. Whatever a test leaves running is stopped at the
end, and the run fails for it. No test talks to Trello or to a real model: use the fakes
in `tests/test_closed_boards.py`, `tests/test_categorize.py` and
`tests/test_embedding_tools.py`.

## Layout

| Where                                    | What                                                        |
| ---------------------------------------- | ----------------------------------------------------------- |
| `commands/`                              | the command line, one module per group; no logic of its own |
| `web/routes/`                            | the web UI, one module per area; no logic of its own        |
| `web/templates/`, `web/static/`          | pages, and the little JavaScript they need                  |
| `operations.py`                          | operator actions, shared by `/ops` and `ops run`            |
| the other modules                        | what both sides call                                        |
| `plugins/`, `embedding/`, `interchange/` | analysis, local models, other systems                       |

## Adding things

**A capability.** Write it once, in a module that knows neither Typer nor FastAPI, then
call it from a command and from a route. Both sides should be able to do it, unless it
only makes sense on one (dragging, raw SQL).

**A command.** Add it to its group in `commands/`. Offer `--json` if it reads, ask before
changing many things unless `--yes`, and exit 1 on failure. Use `emit()` and `fail()`
from `commands/common.py`.

**A page.** Add the route to its area in `web/routes/` with a one-line docstring, which
becomes its description in the reference. Anything slower than a moment runs as a job:

```python
job = web.jobs.submit(
    "compute", f"tidy|{web.snapshot(ctx.conn)}", "tidy the cards", work
)
return web.job_partial(request, job, "_tidy.html")
```

**An operator action.** Write a function returning `Operation`s and list it in
`operations.PROVIDERS`. The button on `/ops` and the `ops run` command appear by
themselves, and `tests/test_parity.py` checks that they do.

**A setting.** Parse and validate it in `config.py`, then add it to
[CONFIGURATION](CONFIGURATION.md) and, if people should see it early, to
`workspaces.config.example.toml`.

**A column or table.** Add it to the schema file and raise `SCHEMA_VERSION` in `store.py`.
Statements must be repeatable. A migration may drop caches, never history. Views need no
version: a store whose views differ gets the current ones.

**A plugin** or **an adapter**: see [BOARDS](BOARDS.md#your-own-plugin) and
[INTERCHANGE](INTERCHANGE.md).

## Rules the code keeps

- Nothing is ever sent to Trello except GET requests.
- History and logs are append-only, enforced by database triggers. Undo adds a record.
- Slow work is a visible job. Every error reaches the person who caused it, with an id
  that finds the traceback in the log.
- Servers are started only through `procs.py`, so each one can be listed and stopped. A
  process we did not start is never stopped.
- A model starts only after the memory check in `resources.py`.
- Every request to a model is recorded word for word. Text is never cut to fit.
- Documentation is tested: `tests/test_docs.py` checks links, every example command, and
  that the reference and the settings tables match the code.
