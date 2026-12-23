# Using it

Finding, reading and changing cards, in the browser and in the terminal. Every
command and option: [REFERENCE.md](REFERENCE.md).

- [Asking questions in the terminal](#asking-questions-in-the-terminal)
- [The web UI](#the-web-ui)
- [Changing cards](#changing-cards)
- [History: what changed, and when](#history-what-changed-and-when)
- [Boards from other systems](#boards-from-other-systems)
- [Browsing the Trello API](#browsing-the-trello-api)
- [From Python](#from-python)

## Asking questions in the terminal

Every read command accepts `--json` (full records, pipe-safe for `jq`).

Anywhere a board, list, card, label, or member is expected, you can pass any
of these:

| Form                                          | Example                                       |
| --------------------------------------------- | --------------------------------------------- |
| Trello id                                     | `64f0c2a19b3d5e7f81a2c4d6`                    |
| shortLink or URL (boards, cards)              | `aB3dE5gH`, `https://trello.com/c/aB3dE5gH/…` |
| name (case-insensitive; username for members) | `"product roadmap"`                           |
| unique id suffix (≥ 6 hex)                    | `a2c4d6`                                      |

Table output starts with a `ref` column: the shortest reference that
works as input to the next command. Filters combine with AND, and `--board`
narrows `--list` and `--label` to that board. Without it, `--list Doing`
matches every list named "Doing".

```sh
uv run treeeeeeeeeeeello boards
uv run treeeeeeeeeeeello lists                                   # all boards
uv run treeeeeeeeeeeello lists --board "Product Roadmap"
uv run treeeeeeeeeeeello cards --board "Product Roadmap" --list Doing
uv run treeeeeeeeeeeello cards --list 7c31e9b2                   # list by id suffix
uv run treeeeeeeeeeeello cards --label docs --member ada42 --status all
uv run treeeeeeeeeeeello cards --search postgres --status overdue
uv run treeeeeeeeeeeello card aB3dE5gH
uv run treeeeeeeeeeeello search sketch                           # cards, boards, attachments, comments
uv run treeeeeeeeeeeello sql "SELECT list, count(*) FROM card_overview GROUP BY list"
uv run treeeeeeeeeeeello export --out snapshot.json        # nested boards → lists → cards
```

What a card counts as (`--status`):

| Status         | Means                                                         |
| -------------- | ------------------------------------------------------------- |
| `open`         | the card, its list and its board are all open (the default)   |
| `archived`     | the card or its list is archived, on an open board            |
| `closed-board` | its board is closed or deleted: neither open nor archived     |
| `overdue`      | open, with a due date in the past that is not marked complete |
| `due-complete` | its due date is marked complete                               |
| `all`          | everything                                                    |

Reports follow the same rule: `report` covers open boards and says how many
cards on closed boards it left out; `report --closed` covers only those.

## The web UI

```sh
uv run treeeeeeeeeeeello serve                  # http://127.0.0.1:8421
uv run treeeeeeeeeeeello serve --read-only      # look without being able to change anything
```

- **Boards:** Trello-style columns with drag-and-drop cards, plus a live filter
  by text, label, member, and status (open, archived, all, or changed locally).
- **Card panel:** edit the name and description, move to another list,
  archive, toggle checklist items, add local notes, and see Trello comments,
  attachments, custom fields, activity, mirror version history, and the
  card's local op log. Descriptions and comments render as markdown. The open
  card is kept in the URL (`#card=<id>`), and clicking outside the panel
  closes it.
- **Attachment viewer:** stored attachments open in place rather than
  downloading. Markdown is rendered (with a source toggle, highlighted code,
  and KaTeX math), code and text files are highlighted with line numbers,
  and images and PDFs are shown inline. `←` / `→` move between a card's
  attachments.
- **Live TSX/JSX:** **▶ Run** renders a `.tsx`/`.jsx` attachment as a working
  React component, like an artifact preview. Any npm import resolves from
  esm.sh, and Tailwind classes work. It runs in a sandboxed frame with no
  access to the app or your data, and nothing is loaded until you press Run.
- **Audit:** pending local changes compared with Trello, flagging conflicts
  when Trello changed a field after your edit; whether local patches agree with
  the op log (with **Repair** when they do not); the local op log with one-click
  revert; sync runs, each linking to what it changed; any run's API calls and
  rate-limit details; and which attachment files are stored (`/attachments`).
- **History:** `/changes` lists what syncs and imports recorded lately, by kind,
  board or run. Every object in it, and every card panel, links to its full
  history: each version, when and by which run it was seen, what it changed
  field by field (long text as a line diff), any two versions compared, and the
  raw JSON.
- **Report** (`/report`, or `treeeeeeeeeeeello report`): for everything, one
  workspace, or one board:

  - open, quiet (no activity for 90+ days), overdue, archived and locally
    changed cards, and unchecked checklist items;
  - activity per month or year (a chart plus a breakdown by kind: created,
    moved, edited, checked, commented, archived);
  - open cards by age of last activity, and due dates;
  - a board-by-board table, and quiet lists.

  Every number opens the list of cards behind it (`report --cards
stale:years`, `due:overdue`, `activity:2026-09:moved`, …). You read that
  list like the explorer workbench: ↑/↓ or j/k step through it with the card
  panel following, and you can filter, sort, download CSV or copy refs.

- **Acting on many cards:** in any report card list or explorer cluster,
  select cards and then archive, unarchive, add a note, or move them to a
  list. Tick checkboxes, shift-click for a range, use the header box for
  everything visible, or press `x` on the current row. Each card gets its
  own op, which is lease-checked and broadcast live; cards that can't take
  the step are skipped with the reason, and **Undo** reverts the whole step.
- **`?`** on any page lists the keyboard shortcuts that work there.
- **Curating snapshot boards:** on a board saved from the explorer as a
  snapshot, drag cards between topics or onto **+ New topic** (split), rename
  (✎) and merge (⇢) topics. Every step is stored as a new version of the
  board, and **history** lists each step in words, with restore.
  **Compare with now** shows, per topic, the cards still there, gone, and
  active since the snapshot (growing / quiet / shrinking). It also lists
  cards that appeared since, each with its nearest topics from stored vectors
  (a suggestion only, applied when you move the card).
- **Live boards:** everyone on the same board sees, as it happens:

  - who else is there (avatars in the top bar; click your own to change your
    name) and which card each person has open;
  - a card being dragged: ringed in the mover's colour, with a ghost slot where
    it would land;
  - other people's cursors, and every committed change (the tile moves or
    updates in place, flashing the author's name).

  A field someone is actively editing is leased to them: others see "✎ Ada is
  editing the description", and the server refuses conflicting writes (409).
  Going idle for 45 s, saving, or closing the tab releases the field. Edits
  made from the CLI are broadcast too, and the op log records who made each
  web edit. Synthetic and snapshot boards are live too: presence and cursors
  work there, a changed card is flagged, and curation steps are announced
  ("Ada renamed …"). If the live connection drops for more than 3 s, a
  banner says so and clears when it's back. Protocol, rules and diagrams:
  [docs/LIVE.md](LIVE.md).

- **Sync now** runs a read-only incremental sync in the background.
- **Jobs:** everything slow (embedding, chunking, clustering, model comparison,
  sweeps, semantic search, synthetic-board builds) runs as a background job,
  in three lanes (model work, computing, operator actions), one at a time in each.
  The **Jobs** item in the top bar shows what is running, its
  percentage, what is queued, and recent failures. `/jobs` lists every job
  with its steps, timings and errors (full tracebacks); a page that waits for
  a job shows its progress in place, and changing the explorer's controls
  cancels the job it no longer needs. Errors always appear where you are (in
  place and as a toast that stays until dismissed) with an id to find the
  traceback in the server log: the terminal running `serve`, and
  `data/logs/server.log`. The same jobs from the terminal, while the server runs
  (`--url` picks a server other than the one on this data dir):

  ```sh
  uv run treeeeeeeeeeeello jobs list
  uv run treeeeeeeeeeeello jobs watch         # follow until done; exits 1 if a job fails
  uv run treeeeeeeeeeeello jobs show 12       # steps, error and traceback
  uv run treeeeeeeeeeeello jobs cancel 12
  ```

- **Eval:** blind relevance judging of every strategy's results (every model × T0, T2, T3, T5, U-mean, U-head, U-max, plus a BM25 baseline); your grades produce recall@10 / MRR / nDCG@10 per strategy. Start a run from the page (a background job) or with `treeeeeeeeeeeello eval run`; grades carry over between runs (`eval seed | run | metrics`).
  In the terminal: `eval add | queries | retire | progress`, `eval grade` (one key per card, blind, saved at once), and `eval candidates` with `eval judge QUERY CARD GRADE` for scripts. Metrics say how many queries and cards they rest on (`--by-query` splits them); retired queries are left out.
- **Models / Runs:** every model call with its inputs exactly as sent and the raw response; every plugin run with its parameters, data snapshot and per-card results. A synthetic board links to the runs behind its build, and each card panel has a "Models & embeddings" section showing what models saw of that card.
- **Search** (top bar, or press `/`): by meaning with every embedding model side by side (similarity and "found by N/3 models" per hit, template selector, links to the recorded query calls), plus keyword search over any text, card or board ref (shortLink, id, id suffix, Trello URL), attachment file name, or comment text. An exact ref opens the card in its board; anything else lists matches. The board filter box accepts the same refs and file names.

## Changing cards

All edits go to the append-only local op log. **Nothing is ever written to
Trello.** You can inspect and undo the same edits from the CLI with
`treeeeeeeeeeeello local pending|ops|edit|tick|untick|add|note|bulk|undo|revert|reset`.

```sh
uv run treeeeeeeeeeeello local edit aB3dE5gH --list Doing --position 1   # move; without --position: to the bottom
uv run treeeeeeeeeeeello local edit aB3dE5gH --archive                   # or --unarchive
uv run treeeeeeeeeeeello local tick "Buy paint" --card aB3dE5gH          # or an item id; untick takes it back
uv run treeeeeeeeeeeello local bulk archive --board "Kitchen Redo" --list Done --dry-run
uv run treeeeeeeeeeeello local bulk move aB3dE5gH fG7hJ9kL --to Doing
uv run treeeeeeeeeeeello cards --label docs --json | uv run treeeeeeeeeeeello local bulk note - --text "review" --yes
uv run treeeeeeeeeeeello local undo 120-134                              # `local bulk` prints this for you
```

`local bulk` (archive, unarchive, move, note) takes cards by ref, from a pipe,
or by the filters of `cards`, which match cards as Trello has them. It says how
many cards it would change and asks first (`--yes` skips the question), and
lists the cards it skipped with the reason.

## History: what changed, and when

```sh
uv run treeeeeeeeeeeello status                  # row counts, recent runs, per-board cursors
uv run treeeeeeeeeeeello attachments --missing   # attachment files not (yet) stored, with last error
uv run treeeeeeeeeeeello calls --run 3           # each API call with rate-limit headroom
uv run treeeeeeeeeeeello history card <id>       # every version of an object and what changed
uv run treeeeeeeeeeeello history card <id> --diff          # each version's changes, field by field
uv run treeeeeeeeeeeello history card <id> --diff 120 185  # between two versions (their seq)
uv run treeeeeeeeeeeello history card <id> --raw 185       # the JSON recorded as version 185
uv run treeeeeeeeeeeello changes --board "Kitchen Redo"    # what changed lately; also --kind, --run, --before
uv run treeeeeeeeeeeello rebuild                 # regenerate derived tables from the ledger
```

## Boards from other systems

Boards from other systems live next to Trello's, with the same boards, live
editing, reports, explorer, search, curation and audit. A translator turns a
source into one JSON document in the **TIX** format (spec:
[docs/INTERCHANGE.md](INTERCHANGE.md); schema:
`src/treeeeeeeeeeeello/interchange/schema.json`; example:
[docs/examples/acme.tix.json](examples/acme.tix.json)). The importer
records it in the same versioned ledger as Trello syncs.

```sh
uv run treeeeeeeeeeeello interchange validate docs/examples/acme.tix.json   # schema + references, with JSON pointers
uv run treeeeeeeeeeeello interchange import docs/examples/acme.tix.json --dry-run
uv run treeeeeeeeeeeello interchange import docs/examples/acme.tix.json     # idempotent; one audited run
uv run treeeeeeeeeeeello interchange export --board "Kitchen Redo" -o kitchen.tix.json   # any board, any source
uv run treeeeeeeeeeeello interchange import --from github issues.json    # built-in translators: csv, markdown, github, trello-json
uv run treeeeeeeeeeeello interchange new-adapter linear                # your own translator, scaffolded
uv run treeeeeeeeeeeello interchange check linear adapters/linear.sample.json   # conformance: valid, deterministic, idempotent, round trip, pages
```

Imports can't collide: ids are namespaced by the source's key and made
URL-safe. Re-importing the same document writes nothing. A `complete`
document removes what disappeared from its boards (kept in the ledger).
Imported boards show their source ("open in Acme on GitHub ↗").

**Sources** (top bar) lists every source, Trello and each imported one, with its boards and last run. Upload a
TIX document, a `.zip` of one with its files, or any adapter input; preview what would be added, changed and
removed; then import it as a job. Open pages refresh when it lands. Uploads are kept in `data/imports`, so
they can be previewed and imported again.

The same page lists every adapter with its options, and checks one on a sample file (the conformance check, in
a throwaway store). Adapters are code, so new ones are written with `interchange new-adapter`, never uploaded.

**Exports** (`/exports`) builds what `export` and `interchange export` write (the whole store as JSON, or a board
or workspace as TIX, zipped with its attachment files) and keeps it in `data/exports` to download until deleted.

## Browsing the Trello API

The Trello API reference is at https://developer.atlassian.com/cloud/trello/rest/,
and a saved copy of its OpenAPI description is in `./priv/`:

```sh
uv run treeeeeeeeeeeello spec paths boards
uv run treeeeeeeeeeeello spec params "/boards/{id}"
uv run treeeeeeeeeeeello spec schema Card
uv run treeeeeeeeeeeello spec download          # optional: the newest one, used from then on
```

Or browse it at `/spec`.

## From Python

```python
from pathlib import Path
from treeeeeeeeeeeello import query

conn = query.connect_readonly(Path("data/treeeeeeeeeeeello.sqlite3"))
overdue = query.cards(conn, status="overdue")
```
