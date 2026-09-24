# treeeeeeeeeeeello

treeeeeeeeeeeello is a read-only Trello mirror. It syncs your workspaces into a
versioned local SQLite store: boards, lists, cards (open and archived),
labels, members, checklists, custom fields, attachments, comments, and the
full action history. You can then query, audit, and analyze that data locally.

- **Read-only.** It only issues GET requests, so a read-scoped token is enough.
- **Incremental.** Unchanged boards cost no requests beyond the workspace
  listing. Changed boards cost about 3 requests regardless of size.
- **Rate-limit aware.** Pacing follows Trello's own `x-rate-limit-*` headers.
- **Append-only history.** Every observed version of every object is kept, and
  each API call is logged.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the data model, sync
algorithm, and storage layers.

## Setup

```sh
uv sync
```

`.env` (gitignored, `KEY=value`):

```
API_KEY=<32-hex key from your Power-Up admin page>
TRELLO_TOKEN=<user token, starts with ATTA>
```

If you don't have a token yet, run `uv run treeeeeeeeeeeello auth-url`, open the
link, approve access, and paste the token into `.env`. The Power-Up "Secret" is
not a token.

```sh
uv run treeeeeeeeeeeello whoami        # verify credentials
uv run treeeeeeeeeeeello workspaces    # what the token can read
```

Configure workspaces in `workspaces.config.toml` (see the comments in that file).

## Sync

```sh
uv run treeeeeeeeeeeello fetch-all                         # all configured workspaces, incremental
uv run treeeeeeeeeeeello fetch-all --workspace family      # one workspace (repeatable)
uv run treeeeeeeeeeeello fetch-all --board "Homework"      # specific boards
uv run treeeeeeeeeeeello fetch-all --full                  # ignore cursors, refetch everything
uv run treeeeeeeeeeeello fetch-all --attachments           # also download uploaded files
```

`sync` is an alias for `fetch-all`.

## Query

Every read command accepts `--json`.

```sh
uv run treeeeeeeeeeeello boards
uv run treeeeeeeeeeeello lists "Product Roadmap"
uv run treeeeeeeeeeeello cards --board "Product Roadmap" --list Doing
uv run treeeeeeeeeeeello cards --label bug --status overdue
uv run treeeeeeeeeeeello cards --search postgres --status all
uv run treeeeeeeeeeeello card aB3dE5gH                     # id, shortLink, or card URL
uv run treeeeeeeeeeeello sql "SELECT list, count(*) FROM card_overview GROUP BY list"
uv run treeeeeeeeeeeello export --out snapshot.json        # nested boards → lists → cards
```

## Audit

```sh
uv run treeeeeeeeeeeello status                  # row counts, recent runs, per-board cursors
uv run treeeeeeeeeeeello calls --run 3           # each API call with rate-limit headroom
uv run treeeeeeeeeeeello history card <id>       # every version of an object and what changed
uv run treeeeeeeeeeeello rebuild                 # regenerate derived tables from the ledger
```

## Trello API introspection

The Trello API reference is at https://developer.atlassian.com/cloud/trello/rest/,
and a saved OpenAPI snapshot lives in `./priv/`:

```sh
uv run treeeeeeeeeeeello spec paths boards
uv run treeeeeeeeeeeello spec params "/boards/{id}"
uv run treeeeeeeeeeeello spec schema Card
```

## Library use

```python
from pathlib import Path
from treeeeeeeeeeeello import query

conn = query.connect_readonly(Path("data/treeeeeeeeeeeello.sqlite3"))
overdue = query.cards(conn, status="overdue")
```

## Roadmap

1. ~~Clean, incremental, auditable import~~ (done)
2. Local board UI (drag-and-drop lists and cards) over the mirror, with local
   edits recorded as a separate append-only operation log
3. Analysis: categorization, clustering, and reprioritization
