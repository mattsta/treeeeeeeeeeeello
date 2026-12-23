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
uv run treeeeeeeeeeeello account       # every board on Trello, and whether it is mirrored here
```

Then list the workspaces to mirror. The config file is yours and gitignored:

```sh
cp workspaces.config.example.toml workspaces.config.toml
```

## Sync

```sh
uv run treeeeeeeeeeeello fetch-all                         # all configured workspaces, incremental
uv run treeeeeeeeeeeello fetch-all --workspace family      # one workspace (repeatable)
uv run treeeeeeeeeeeello fetch-all --board "Homework"      # specific boards
uv run treeeeeeeeeeeello fetch-all --full                  # ignore cursors, refetch everything
uv run treeeeeeeeeeeello fetch-all --no-attachments        # skip attachment files (stored by default)
```

`sync` is an alias for `fetch-all`.

Everything the token can see is mirrored: closed boards too, and boards in none
of your workspaces (personal ones, those you were invited to), which sync as
`other-boards`. `include_closed_boards = false` on a workspace, or
`other_boards = false` under `[settings]`, leaves them out. A sync also notices
when a board was closed, reopened, moved or deleted.

Cards on a closed board are out of reach, so they count as neither open nor
archived. They have a report of their own (`report --closed`, or the link on
`/report`) and a status of their own (`cards --status closed-board`).

## Query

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

## Web UI

```sh
uv run treeeeeeeeeeeello serve                  # http://127.0.0.1:8421
uv run treeeeeeeeeeeello serve --reload         # development: reload on code changes
uv run treeeeeeeeeeeello serve --read-only      # audit mode: the server refuses every change
uv run treeeeeeeeeeeello serve --background     # managed background process (waits until healthy)
```

**Processes.** Every server this project starts (the web UI, and each
embedding model's `llama-server`) is recorded in one process registry per user
(`~/.local/state/treeeeeeeeeeeello/procs`), whichever data dir it serves, with
its pid, process group, port, owner, log file and start time. Nothing is
launched and forgotten:

```sh
uv run treeeeeeeeeeeello procs list             # what is running, healthy, since when, owned by whom
uv run treeeeeeeeeeeello procs logs web:8421    # tail a process's log
uv run treeeeeeeeeeeello procs stop web:8421    # or --all, --owner NAME, --owner-gone, --orphans
uv run treeeeeeeeeeeello procs memory           # available memory and every model server on this machine
```

A server refuses a port held by a process it did not start (and names it)
instead of killing it. A process that never becomes healthy is stopped again
and its log tail reported. Embedding servers the web UI starts on demand are
owned by it and stopped when it exits. `procs list` also reports _orphans_:
unregistered servers of ours on our ports. A model server counts as ours only
if it writes its log into one of our data dirs, so another project's
`llama-server` is never claimed, whatever model or port it uses. The same table
is on the `/jobs` and `/ops` pages, where you can also read each log and stop
processes by name or by owner, or all orphans.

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
  [docs/LIVE.md](docs/LIVE.md).

- **Sync now** runs a read-only incremental sync in the background.
- **Jobs:** everything slow (embedding, chunking, clustering, model comparison,
  sweeps, semantic search, synthetic-board builds) runs as a background job,
  one at a time. The **Jobs** item in the top bar shows what is running, its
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

## Local embeddings

Semantic search and clustering use local embedding models served by
[llama.cpp](https://github.com/ggml-org/llama.cpp) (`llama-server`) from their
official GGUF files. Each model is a _profile_ in `workspaces.config.toml`,
with its prompts copied verbatim from the model's own published configuration.
Servers start on demand.

```sh
hf download Qwen/Qwen3-Embedding-0.6B-GGUF --include "*Q8_0*" --local-dir data/models/qwen3-embedding-0.6b
uv run treeeeeeeeeeeello embed status                 # profiles, model files, servers
uv run treeeeeeeeeeeello embed audit                  # does each profile work? (see below)
uv run treeeeeeeeeeeello embed coverage               # how many cards have current, stale or no vectors
uv run treeeeeeeeeeeello embed cards --template T3    # pre-compute card embeddings
uv run treeeeeeeeeeeello embed templates --card aB3dE5gH   # exactly what a card contributes
uv run treeeeeeeeeeeello search --semantic "how to avoid big trading losses"   # every model side by side
uv run treeeeeeeeeeeello plugins run similar -p 'query="database replication"'
```

**Nothing is assumed.** `embed audit` checks each profile three ways:

1. Its prompts equal the model's published config.
2. Its llama.cpp vectors match the reference implementation (sentence-transformers,
   run in an isolated pinned environment) on real card text: cosine ≥ 0.99.
3. How many real text units exceed its context.

Inputs are never truncated: an over-length input is an error. Every request to
a model is stored verbatim (`models calls`, `models call ID`), and
`models verify` re-checks every stored vector against those recorded responses.
`models replay ID` sends a recorded embedding or chat call again and compares.

**On the web**, `/models/embeddings` (linked from Models) does the same: every
profile with its prompts, model file and server (start, stop), how many cards
have current vectors per template, embedding the missing ones, and the audit
with each check; the latest results stay on the page until the server stops.
`/models` checks stored vectors against the recorded responses, a call's own page
replays it with the old and new result side by side, and a card's "Models &
embeddings" section links to the exact text each model is sent.

**Card text templates** decide what a card contributes. They are recorded with
every vector, so results can be explained:

- T0: title
- T1: list › title
- T2: board › list › title, plus labels
- T3: T2 plus the description
- T4: T3 plus checklists
- T5: T4 plus comments

**Sub-documents** make every card embeddable by every model, with nothing
skipped or truncated. A card becomes a head (board › list › title, plus labels)
and chunks of its description, checklists, comments and stored text
attachments. Each source is split at its markdown structure (headings,
paragraphs, lines, sentences) so that each chunk fits a token budget measured
with the model's own tokenizer. Each chunk is embedded on its own and keeps its
parent card, source and exact character span. Card vectors are pooled from the
chunks and can be used anywhere a template is:

- U-mean: the mean of all of the card's sub-documents (512-token chunks).
- U-head: half head, half mean of the body chunks.
- U-mean/md: U-mean with chunks as large as the model allows.
- U-mean/md512c: U-mean with content-only context (the card's title, not its board or list); the clustering default.

Search, similar cards and eval also offer **U-max** (MaxP). Every sub-document
is ranked, and a card scores its best-matching one. Each hit shows the chunk
that matched (kind, position, text), so a long description or attachment is
found by the passage that answers the query. The explorer can also map
sub-documents instead of cards, one point per chunk, linked to its card.

```sh
uv run treeeeeeeeeeeello embed cards --template U-mean --purpose clustering
uv run treeeeeeeeeeeello embed units                  # totals per profile and kind
uv run treeeeeeeeeeeello embed units --card REF       # one card's chunks: spans, tokens, exact text
```

## Plugins and synthetic workspaces

Plugins analyze your cards without changing them. Every run is recorded with
its parameters and the exact data snapshot it saw.

```sh
uv run treeeeeeeeeeeello plugins list
uv run treeeeeeeeeeeello plugins run stale -p days=365 --board "Reading List"
uv run treeeeeeeeeeeello plugins run priority.v1 -p 'weights={due=3, activity=1}'
uv run treeeeeeeeeeeello plugins runs                 # provenance of every run
```

On the web, **Runs → Plugins** (`/plugins`) lists every plugin with its
parameters and runs one over the boards you choose, as a background job that
ends on the page of the recorded run.

A **synthetic workspace** is a board defined by rules, like a live mailbox
filter:

- selectors choose the cards,
- a scorer ranks them,
- a layout groups them into lists.

Building it records which rule placed each card and why, and never touches
your real boards. Four starter workspaces are created the first time the web
UI starts: _Priority · all boards_, _Due & in progress_, _With attachments_,
and _Stale · 1 year+_. They appear at the top of the home page, next to
**+ New synthetic workspace**, which opens a TOML editor that shows
validation errors inline.

A synthetic board is built when you open it, and rebuilt only if its rules or
your boards changed since the last build. In read-only mode it shows the last
build and marks it stale.

**Pinning.** If the rules put a card in the wrong column, drag it to the right
one. The card is pinned there: the pin shows on the card, survives every
rebuild, and never changes your real boards. × on the pin (or dragging the card
back) returns it to where the rules put it. Boards grouped by category also show
their empty categories, so you can drag cards into them. Snapshot boards don't
use pins; you curate their topics directly.

```sh
uv run treeeeeeeeeeeello synth pin "Infra triage" aB3dE5gH "Doing"   # leave the column out to unpin
uv run treeeeeeeeeeeello synth pins "Infra triage"     # every pin: what the rules chose, who, when
uv run treeeeeeeeeeeello synth unpin "Infra triage" --all
```

**All pins** on a board lists them too, including pins the board can't show
because the rules no longer select the card.

```sh
uv run treeeeeeeeeeeello synth example > triage.toml   # annotated template
uv run treeeeeeeeeeeello synth define "Infra triage" -f triage.toml
uv run treeeeeeeeeeeello synth build "Infra triage"
uv run treeeeeeeeeeeello synth show "Infra triage"
uv run treeeeeeeeeeeello synth edit "Infra triage"     # $EDITOR; checked before it is saved
uv run treeeeeeeeeeeello synth history "Infra triage"  # every version, in words
uv run treeeeeeeeeeeello synth diff "Infra triage"     # what the last change did (or: diff NAME OLD NEW)
uv run treeeeeeeeeeeello synth restore "Infra triage" 12
uv run treeeeeeeeeeeello synth retire "Infra triage"   # unretire brings it back
```

Every save is a new version, and none is ever deleted: **Versions** on a board
shows them with their differences. A **retired** board is hidden from the lists
and no longer built, with everything kept; `/synthetic` and `synth list
--retired` still show it. Retiring is itself a version (`retired = true`).

Snapshot boards are curated by dragging on the web, or with:

```sh
uv run treeeeeeeeeeeello synth topic list "My topics"
uv run treeeeeeeeeeeello synth topic rename "My topics" "servers" "infrastructure"
uv run treeeeeeeeeeeello synth topic merge "My topics" "backups" "infrastructure"
uv run treeeeeeeeeeeello synth topic split "My topics" "monitoring" aB3dE5gH cD4eF6gH
uv run treeeeeeeeeeeello synth topic move "My topics" aB3dE5gH "infrastructure"
uv run treeeeeeeeeeeello synth compare "My topics"     # stored vectors only; --embed computes missing ones
```

Grouping (`[layout] group_by`) can be `list`, `board`, `label`, `score_band`, or
`cluster`. `cluster` groups cards by topic from their embeddings (by default
`U-mean/md512c`: sub-document vectors that carry the card's own title but not
its board or list, so clusters are topics rather than boards),
using UMAP then HDBSCAN, with names from
c-TF-IDF. The defaults were chosen by measurement (`cluster sweep`, below). Its
options:

- `min_cluster_size` (15): the smallest group worth calling a topic.
- `min_samples` (1): lower leaves fewer cards unclustered; 0 means the library
  default (= `min_cluster_size`), which leaves most cards unclustered on this
  data.
- `cluster_selection`: `eom` (the default) or `leaf` (many small topics, more
  cards unclustered).
- `cluster_reducer` (`umap` or `pca`), `cluster_dims` (16; 0 = full space) and
  `cluster_epsilon`.
- `profile`: the embedding model to cluster with (default: `[embedding] default`).

`group_by = "fixed"` places cards into recorded `[[layout.groups]]` (`name`,
`cards`), in the recorded order. New cards go to "(new since snapshot)".
Explorer snapshots use it, with a `[snapshot]` table recording how they were
made. Board names cannot contain "/".

- `cluster_method = "kmeans"` with `clusters = k` forces every card into a topic.
- `reassign_outliers = 0.6` (opt-in) moves an unclustered card into its nearest
  topic when their cosine similarity reaches the threshold. The card's reason
  records its similarity.

`template` (`U-mean`, `U-head`, or `T0`…`T5`) chooses the card vectors that get clustered.

```sh
uv run treeeeeeeeeeeello cluster sweep                     # every setting × every model (content-only vectors), recorded
uv run treeeeeeeeeeeello cluster sweeps                    # most stable settings within noise limits
uv run treeeeeeeeeeeello cluster map --min-cluster-size 10 # what /explore shows, from stored vectors
uv run treeeeeeeeeeeello cluster map --save "My topics" --as snapshot   # or: --as live
```

`/explore` is a working surface for the same clustering:

- **Clusters (left):** every cluster with its size, cohesion and main board;
  tick up to three to colour them on the map.
- **Map:** every card as a dot (PCA, or t-SNE for local neighbourhoods). Click
  a dot to open its cluster and card.
- **Workbench** (under the map), for the chosen cluster:
  - why it exists: terms with the share of cards containing each, and the
    lists it comes from, linked;
  - every member as a list, most typical first, sortable and filterable, with
    where each card lives;
  - ↑/↓ or j/k step through the cards with the card panel following, and
    the current card is ringed on the map;
  - **Download CSV** and **Copy refs**.
- **Save as board:**

  - _live_: a synthetic board defined by these settings (model included) that
    re-clusters as your cards change;
  - _snapshot_: every card pinned to the cluster it is in right now, with the
    exact settings recorded.

  Both open as synthetic boards with a column per cluster and link back with
  **Open in explorer**. Explorer views are URLs (`/explore?profile=…&min_cluster_size=…`),
  so any view can be bookmarked or shared.

- **Compare all models:** clusters the same cards with every embedding profile
  and reports how far they agree (adjusted Rand index).

Built-in plugins: `text`, `label`, `has`, and `stale` (selectors), `similar`
(embedding scorer), and `priority.v1`
(scorer: due pressure, recency, checklist progress, discussion). Other
packages can add plugins through the `treeeeeeeeeeeello.plugins` entry-point
group.

### Categorizing with a chat model

`llm.categorize` sorts cards into categories you define. As a board, with one
column per category:

```toml
[classify]
plugin = "llm.categorize"
categories = { Infra = "servers, databases, tools", Money = "markets, income", Home = "errands, paperwork" }
instructions = "Prefer Infra for anything about code."   # optional

[layout]
group_by = "category"
```

Only cards whose text, categories, instructions or model changed are asked
about again. Cards that fit nowhere land in _(none of these)_; cards the model
gave no valid answer for land in _(not categorized)_ and are retried on the
next build. Every request is in `models calls`.

The model is any OpenAI-compatible server on this machine, set in
`workspaces.config.toml` (or in `workspaces.config.local.toml`, which is layered
over it; both are gitignored):

```toml
[models]
base_url = "http://127.0.0.1:8080/v1"    # attach here when a server is running
chat_model = "the-name-it-serves"
api_key_file = "~/path/to/key"           # or api_key_env; optional

[models.server]                          # optional: started when nothing answers above
gguf = "~/models/model-00001-of-00002.gguf"
port = 8094
context = 16384
memory_reserve_gb = 16                   # keep this much free (default: 10% of memory)
```

A server you already run is only attached to, never stopped. One started here
is stopped when the work that needed it ends. It starts only if the full size
of its model files fits with the reserve to spare, the system is not under
memory pressure, and no other model server is holding a big model (over 4 GB);
otherwise the job fails and says why. Embedding servers pass the same memory
check. `treeeeeeeeeeeello doctor` shows available memory and the chat server.

```sh
uv run treeeeeeeeeeeello chat status     # attached, would start, or would be refused, and why
uv run treeeeeeeeeeeello chat test       # one tiny fixed prompt, no card data: answer and latency
```

Both are on `/models/embeddings` too, next to memory and the big model servers
running. The API key is never shown, only where it is read from.

A `base_url` on another machine is refused unless you set
`allow_remote = true`, because card text would leave this one.

## Audit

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

## Disk space

```sh
uv run treeeeeeeeeeeello storage size            # every table, index and folder (--json, --all)
uv run treeeeeeeeeeeello storage compact --dry-run   # what compressing recorded model calls would save
uv run treeeeeeeeeeeello storage compact         # do it, beside a running server if you like
uv run treeeeeeeeeeeello storage vacuum          # give the freed space back to the disk
```

Most of a large store is recorded model calls: responses full of vectors, written
out as text. New ones are recorded compressed. `storage compact` compresses older
ones in place, which more than halves them. Nothing is lost: each body is
decompressed and compared with the original before it is replaced, and the
database refuses any update that changes more than how a body is stored. You can
interrupt it; the next run does the rest.

Compacting frees space _inside_ the store file, where new data reuses it.
`storage vacuum` rewrites the file without it. It needs free disk for two
temporary copies, and refuses while a web server or a sync uses the store.

In your own SQL, read these columns through `body_text()`, e.g.
`sql "SELECT id FROM model_calls WHERE body_text(request_body) LIKE '%travel%'"`.

The same breakdown is on **`/storage`** (linked from `/ops`), with a button to
compact.

## Trello API introspection

The Trello API reference is at https://developer.atlassian.com/cloud/trello/rest/,
and a saved OpenAPI snapshot lives in `./priv/`:

```sh
uv run treeeeeeeeeeeello spec paths boards
uv run treeeeeeeeeeeello spec params "/boards/{id}"
uv run treeeeeeeeeeeello spec schema Card
```

Or browse it at `/spec`.

## Library use

```python
from pathlib import Path
from treeeeeeeeeeeello import query

conn = query.connect_readonly(Path("data/treeeeeeeeeeeello.sqlite3"))
overdue = query.cards(conn, status="overdue")
```

## Other sources (TIX interchange)

Boards from other systems live next to Trello's, with the same boards, live
editing, reports, explorer, search, curation and audit. A translator turns a
source into one JSON document in the **TIX** format (spec:
[docs/INTERCHANGE.md](docs/INTERCHANGE.md); schema:
`src/treeeeeeeeeeeello/interchange/schema.json`; example:
[docs/examples/acme.tix.json](docs/examples/acme.tix.json)). The importer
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

## Operating it

- **`/ops`** (top bar) shows what the server is doing, refreshing every 3 s:

  - requests per route (count, rate, p50/p95/p99/max, errors);
  - live pages, rooms, leases, and the hub's frame, drop and resync counters;
  - jobs, store size, WAL and op log;
  - the processes table, and recent server errors with their ids.

  `/ops.json` has the same data as JSON, and `/metrics` exposes it for
  Prometheus. Requests over 500 ms are logged as slow.

- **`treeeeeeeeeeeello doctor`** checks, and says how to fix anything off:

  - setup: config, whether Trello credentials are set (never what they are), and
    the Python and SQLite versions;
  - store: schema, integrity, references and orphaned rows, the triggers that
    keep history and the op log append-only, local patches against the op log
    (`local repair` rewrites them), size, space to reclaim, WAL, and the age of
    the newest backup;
  - sync and files: last sync, each workspace whose last sync failed, and
    attachment files that are missing, changed or unknown;
  - machine: free disk, log files, processes (unhealthy, owner gone, orphans)
    and available memory;
  - models: the chat model, embedding model files (every part of a split one)
    and servers, and interrupted runs.

  `--deep` also reads every byte: a full `integrity_check`, attachment
  checksums, and every recorded model call.

  It exits 1 if anything fails. The same checks run from `/ops`, which also
  has buttons to checkpoint the WAL, take a backup (see
  [Backups and the schedule](#backups-and-the-schedule)), rebuild
  every synthetic board, start or stop each embedding server, and test the
  chat model.
  Each of these runs as a job.

- **`[server]`** in the config tunes `threads` (64), `live_tick_ms` (100),
  `lease_ttl_s` (15) and `slow_request_ms` (500). Unknown keys and
  non-positive values are refused at startup.
- **`treeeeeeeeeeeello smoke`** opens every kind of page (following links and htmx
  fragments, a few of each kind) and fails on any HTTP error, error page or
  template error. The test suite runs it against a seeded store.
- **`treeeeeeeeeeeello loadtest --max-p95-ms 150`** exits 1 if any request kind or
  op delivery has a p95 over the threshold, or if anything errored.

### Backups and the schedule

```sh
uv run treeeeeeeeeeeello backups create             # store + attachment files → data/backups/<time>
uv run treeeeeeeeeeeello backups list               # when, size, schema, attachments, scheduled or manual
uv run treeeeeeeeeeeello backups verify             # every backup, or name some; exit 1 if one is bad
uv run treeeeeeeeeeeello backups prune --keep 7     # old scheduled ones; shows them and asks first
uv run treeeeeeeeeeeello backups restore 2026-05-01T120000Z
uv run treeeeeeeeeeeello backups schedule           # last and next sync and backup, last failure
uv run treeeeeeeeeeeello backup some/dir            # a plain copy, usable with --data-dir
```

The web server can sync and back up by itself while it runs. This is off until
you add a section to `workspaces.config.toml` (leave a line out to turn that part
off) and restart the server:

```toml
[schedule]
sync_every_hours = 6
backup_every_hours = 24
backup_keep = 7
```

What is due comes from what is recorded (the last good sync of every workspace,
the newest full backup), so restarting the server neither skips nor repeats a
run, and a sync or backup made by hand counts. A failed run is shown in the top
bar and on `/backups`, and is tried again after 5 minutes, then 10, 20, and so
on. A read-only server runs nothing.

- **Making.** A backup is copied under a temporary name, checked, and only then
  given its name, so what you see listed is complete.
- **Pruning** deletes only scheduled backups beyond `backup_keep`: never one you
  made or renamed, and never the newest good one.
- **Restoring** happens in the terminal, with the web server stopped (`/backups`
  shows the exact commands). It refuses a bad backup, and a store that a server,
  a sync or any other program is using. It backs up the current store first,
  puts back the attachment files without deleting others, checks the result, and
  puts the original back if anything fails. To undo a restore, restore the
  `before-restore` backup it names.

## Capacity

```sh
uv run treeeeeeeeeeeello --data-dir data/repro loadtest --users 200 --seconds 20 --write-every 10
```

This simulates people on one board (live socket and HTTP) and reports latency
percentiles, message rates and the server's CPU and memory. By default it
starts its own managed server and stops it afterwards. `--write-every` moves
cards, so point `--data-dir` at a copy; it refuses to write to the store your
config names. On one laptop, 200 people see p95 22 ms board pages and changes from
others within 27 ms (details and limits in [docs/LIVE.md](docs/LIVE.md)).
`/debug/threads` shows what every server thread is doing right now.

## Tests

```sh
uv run pytest
```

Tests start real processes (the web server via `serve --background`, on a free
port against a fresh store in a temp dir) through the same process registry,
isolated per test session. Whatever a test leaves running is stopped when the
session ends, and the run fails if anything had to be cleaned up that way.
