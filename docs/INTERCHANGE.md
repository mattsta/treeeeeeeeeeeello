# TIX: the tasks interchange format

TIX lets any project-management source share this interface with Trello: its
boards show up next to Trello's, with live editing, reports, the explorer,
semantic search, curation and the audit. The source can be another service,
a spreadsheet, a folder of notes, or an export file. You write a translator
from that source to one JSON document, and the importer does the rest.

```
 GitHub issues ─┐                ┌─────────────┐   ledger (append-only,    ┌─────────────────────┐
 Jira export ───┤   adapters     │ TIX document │   every version kept)     │ boards · live · report│
 CSV / sheet ───┼──────────────▶ │  tix/1 JSON  │ ─ import ─▶ projections ─▶│ explorer · search     │
 Markdown notes ┤  (translators) └─────────────┘   (same tables as Trello) │ curation · audit      │
 Trello export ─┘                       ▲                                   └─────────────────────┘
                                        └──────── export (any board, any source) ◀─────────┘
```

## Why this shape

The store already separates _what a source said_ from _what the app reads_:

- **The ledger** (`object_versions`) keeps every observed version of every
  object as the source sent it, append-only.
- **Projections** (`normalize.APPLY`) turn the latest versions into the tables
  every feature reads: boards, lists, cards, labels, checklists, comments,
  attachments and activity.

Trello is one projection. TIX is a second one, for a neutral format. An
imported object is recorded in the ledger exactly like a synced Trello
object, and it gets the same guarantees:

- versions only when it changes;
- tombstones when it disappears;
- `rebuild` regenerates everything from the ledger;
- local edits, the op log and revert work the same way.

Nothing downstream knows or cares which system a card came from.

## The document

One JSON object. Nesting follows ownership (board → lists, cards →
checklists), so a hand-written file reads naturally. The JSON Schema is
[`src/treeeeeeeeeeeello/interchange/schema.json`](../src/treeeeeeeeeeeello/interchange/schema.json).

```json
{
  "format": "tix/1",
  "source": {
    "key": "gh",
    "system": "github",
    "name": "Acme on GitHub",
    "url": "https://github.com/acme",
    "exported_at": "2026-09-25T12:00:00Z"
  },
  "complete": true,
  "people": [{ "id": "octocat", "name": "Mona Lisa", "handle": "octocat" }],
  "workspaces": [
    { "id": "acme", "name": "Acme", "url": "https://github.com/acme" }
  ],
  "boards": [
    {
      "id": "acme/web",
      "workspace": "acme",
      "name": "acme/web",
      "url": "https://github.com/acme/web",
      "description": "The website",
      "closed": false,
      "updated_at": "2026-09-24T09:00:00Z",
      "labels": [{ "id": "bug", "name": "bug", "color": "red" }],
      "fields": [{ "id": "points", "name": "Points", "type": "number" }],
      "lists": [
        { "id": "open", "name": "Open" },
        { "id": "closed", "name": "Closed" }
      ],
      "cards": [
        {
          "id": "acme/web#12",
          "ref": "web#12",
          "list": "open",
          "name": "Login fails on Safari",
          "description": "Steps:\n1. …",
          "position": 1,
          "closed": false,
          "created_at": "2026-09-01T10:00:00Z",
          "updated_at": "2026-09-20T08:00:00Z",
          "due": null,
          "due_done": false,
          "url": "https://github.com/acme/web/issues/12",
          "labels": ["bug"],
          "people": ["octocat"],
          "fields": { "points": 3 },
          "checklists": [
            {
              "id": "tasks",
              "name": "Tasks",
              "items": [{ "id": "t1", "name": "reproduce", "done": true }]
            }
          ],
          "comments": [
            {
              "id": "c1",
              "author": "octocat",
              "at": "2026-09-02T10:00:00Z",
              "text": "Confirmed."
            }
          ],
          "attachments": [
            {
              "id": "shot",
              "name": "screenshot.png",
              "file": "files/screenshot.png"
            }
          ]
        }
      ],
      "events": [
        {
          "id": "e1",
          "type": "moved",
          "at": "2026-09-20T08:00:00Z",
          "person": "octocat",
          "card": "acme/web#12",
          "from_list": "triage",
          "list": "open"
        }
      ]
    }
  ]
}
```

### Objects

| object     | required                                                            | optional                                                                                                                                                                                            |
| ---------- | ------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source`   | `key` (short, `[a-z0-9-]+`), `system`                               | `name`, `url`, `exported_at`                                                                                                                                                                        |
| person     | `id`                                                                | `name`, `handle`                                                                                                                                                                                    |
| workspace  | `id`, `name`                                                        | `url`                                                                                                                                                                                               |
| board      | `id`, `name`                                                        | `workspace`, `description`, `url`, `closed`, `updated_at`, `labels`, `fields`, `lists`, `cards`, `events`, `complete`                                                                               |
| label      | `id`                                                                | `name`, `color`                                                                                                                                                                                     |
| field      | `id`, `name`, `type` (`text`, `number`, `date`, `checkbox`, `list`) |                                                                                                                                                                                                     |
| list       | `id`, `name`                                                        | `position`, `closed`                                                                                                                                                                                |
| card       | `id`, `name`                                                        | `list`, `ref`, `description` (Markdown), `position`, `closed`, `created_at`, `updated_at`, `start`, `due`, `due_done`, `url`, `labels`, `people`, `fields`, `checklists`, `comments`, `attachments` |
| checklist  | `id`                                                                | `name`, `items` (`id`, `name`, `done`, `due`, `person`)                                                                                                                                             |
| comment    | `id`, `text`                                                        | `author`, `at`                                                                                                                                                                                      |
| attachment | `id`, `name`                                                        | `url`, `file` (path relative to the document), `mime_type`, `bytes`, `at`                                                                                                                           |
| event      | `id`, `type`, `at`                                                  | `card`, `person`, `list`, `from_list`, `text`                                                                                                                                                       |

Every object may carry an `x` object for source-specific extras. They are
kept in the ledger (visible in the card's history) and ignored by the views.

### Rules

1. **Ids are the source's own, stable across exports.** Within a document,
   ids are unique per kind; card ids are unique across all boards. The
   importer prefixes every id with `source.key` (`gh:acme/web#12`), so
   sources never collide with each other or with Trello. The same export
   imported twice changes nothing.
2. **References use document ids:** `card.list`, `card.labels`,
   `card.people`, `event.card`, `field` keys, `comment.author`, and so on.
   A reference to something the document doesn't contain is an error (see
   `interchange validate`).
3. **Times are ISO 8601** (`Z` or an offset). **Colors** are the board
   palette: green, yellow, orange, red, purple, blue, sky, lime, pink, black,
   optionally with a `_dark` or `_light` suffix. Anything else means no
   colour.
4. **Positions** are numbers; when absent, document order is used.
   `ref` is the short, human reference (`web#12`, `PROJ-7`) that search, the
   `/r/<ref>` links and the CLI accept.
5. **`complete: true`** (per document, or per board) means that for every
   board included, the document lists all of its lists, cards, labels and
   checklists. Previously imported objects of those boards that are now
   missing are tombstoned: they are gone from the views and kept in the
   ledger. Boards that are not in the document are never touched. Without
   `complete`, an import only adds and updates, which suits partial feeds.
6. **Events** are the activity history (reports' activity chart, the card's
   Activity section). They are append-only and never tombstoned. Types:
   `created`, `moved` (`from_list` → `list`), `edited`, `archived`,
   `unarchived`, `commented`, `checked`, `other`. Comments are also events
   automatically; don't list them twice.
7. **Attachments with `file`** are copied into the store (`data/attachments/`)
   and open in the viewer like Trello uploads. Those with only `url` are
   links.
8. **Imported data is a mirror, like Trello's.** Edits in this app go to the
   local op log over it, and are never written back to the source (see
   Write-back).

## How it maps

| TIX             | stored as                                                               | read by                                    |
| --------------- | ----------------------------------------------------------------------- | ------------------------------------------ |
| workspace       | `workspaces`                                                            | home page sections                         |
| board, `people` | `boards`, `board_members`                                               | board page, report scopes                  |
| list            | `lists`                                                                 | columns                                    |
| card            | `cards` (`short_link` = `ref`, `created_at` as given)                   | tiles, panel, search, explorer, embeddings |
| label / field   | `labels` / `custom_fields` + items                                      | tiles, filters, panel                      |
| checklist       | `checklists`, `check_items`                                             | panel, report "unchecked items"            |
| comment         | an action of type `commentCard`                                         | panel comments, search, report activity    |
| attachment      | `attachments` (+ `attachment_files` for `file`)                         | viewer                                     |
| event           | an action (`createCard`, `updateCard` with `listAfter`/`old.closed`, …) | reports, activity                          |

Each import is a sync run (`workspace = import:<key>`, mode `full` when
`complete`, otherwise `incremental`). It appears in the audit next to Trello
syncs, and every version it wrote points to it.

## Adapters

An adapter translates one source into a TIX document. It is a small Python
class:

```python
from treeeeeeeeeeeello.interchange.adapters import Adapter

class Linear(Adapter):
    name = "linear"                # used as --from linear
    system = "linear"
    description = "Linear issues export (JSON)"

    def convert(self, path, options):   # → a TIX document (dict)
        ...
```

The contract:

- **Deterministic:** the same input gives the same document, with stable ids.
- **No side effects:** it reads its input and returns data. The importer
  writes.
- **Honest about gaps:** anything it can't map goes under `x` or is left
  out, never guessed.

Built in:

- `csv`: any spreadsheet, with columns mapped by name.
- `markdown`: task-list notes, where `#` is a board, `##` a list and
  `- [ ]` a card.
- `github`: issues JSON, from `gh issue list --json …` or the REST API.
- `trello-json`: Trello's own board export.

Your own adapters live in any directory listed under
`[interchange] adapters` in the config.

Tooling:

```sh
treeeeeeeeeeeello interchange adapters                                  # what --from accepts, with options
treeeeeeeeeeeello interchange validate board.tix.json                   # schema + references, with JSON pointers
treeeeeeeeeeeello interchange convert --from github issues.json --out acme.tix.json
treeeeeeeeeeeello interchange import acme.tix.json --dry-run            # what would be added, changed, removed
treeeeeeeeeeeello interchange import acme.tix.json                      # or: import --from github issues.json
treeeeeeeeeeeello interchange export --board "acme/web" -o web.tix.json # any board, any source, back to TIX
treeeeeeeeeeeello interchange new-adapter linear                        # scaffold a working translator + sample
treeeeeeeeeeeello interchange check linear adapters/linear.sample.json  # conformance (below)
```

`interchange check` runs everything an adapter must get right against a real
input, in a throwaway store:

| step          | fails when                                                                            |
| ------------- | ------------------------------------------------------------------------------------- |
| convert       | the adapter raises                                                                    |
| valid         | the document breaks the schema or a reference doesn't resolve                         |
| deterministic | converting twice gives different documents (ids from row numbers, clocks, dict order) |
| import        | it doesn't import into an empty store                                                 |
| idempotent    | importing it again writes new versions                                                |
| rebuild       | rebuilding from the ledger doesn't reproduce the tables                               |
| round trip    | export → import into another store loses boards, lists or cards                       |
| pages         | any page of a server on the result fails to render (`--no-pages` skips)               |

Built-in examples of the adapter inputs are in `tests/fixtures/adapters/`.

## Write-back (not implemented; the shape it would take)

The local op log already records every edit made here, per card and field,
with the value the source had at the time. A write-back would export
pending ops per source as a TIX _changeset_, and adapters would gain an
optional `apply(changes)` that pushes them to their system. Conflicts are
already detected the same way the audit does for Trello: the source changed
the field after the local edit.

## Versioning

`format` is `tix/<major>`. Additive changes (new optional properties) keep
the major version; importers ignore properties they don't know. A change to
the meaning of an existing property is a new major version, and the importer
names the versions it supports.
