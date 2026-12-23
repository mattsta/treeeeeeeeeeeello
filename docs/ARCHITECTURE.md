# Architecture

treeeeeeeeeeeello mirrors Trello workspaces into one local SQLite file. It
never writes to Trello. The local store is designed to be:

- **complete**: every board, list, card, label, member, checklist, check item,
  custom field and value, attachment, and action (comments and the full event
  log), including archived ones;
- **historical**: every observed state of every object is kept, append-only;
- **incremental**: resyncs cost requests proportional to what changed;
- **queryable**: normalized tables plus the raw JSON on every row;
- **rebuildable**: current-state tables are derived and can be regenerated
  after a mapping change without touching Trello.

```
            Trello REST API (GET only, OAuth header auth)
                          │
        ┌─────────────────┴─────────────────┐
        │ client.py   TrelloClient          │  rate limiter reads x-rate-limit-*
        │ ratelimit.py RateLimiter          │  headers; retries 429/5xx
        └─────────────────┬─────────────────┘
                          │ raw JSON objects
        ┌─────────────────┴─────────────────┐
        │ sync.py     WorkspaceSync         │  decides what to fetch
        └─────────────────┬─────────────────┘
                          │ Store.record(kind, raw)
        ┌─────────────────┴─────────────────┐
        │ store.py    ledger (append-only)  │  sync_runs, api_calls,
        │                                   │  object_versions, object_heads,
        │                                   │  attachment_files, sync_state
        │ normalize.py projection           │──▶ current-state tables + views
        └─────────────────┬─────────────────┘
                          │ read-only connection
        ┌─────────────────┴─────────────────┐
        │ query.py, report.py, history.py … │  shared by the command line
        │ what both front ends call         │  (commands/) and the web (web/)
        └───────────────────────────────────┘
```

CLI code lives in `commands/`, one module per group of commands. Each module
has a `register(app)` that attaches its commands or sub-app; `cli.py` only
calls them, in `--help` order. What commands share (`state`, `emit`, `fail`,
store access, option types) is in `commands/common.py`. To add a group, write
`commands/<group>.py` and list it in `cli.py`; to add a command to a group,
only its module changes.

## Trello's data model (what we absorb)

| Trello object            | Fetched via                                                                                          | Local table(s)                                                              | Notes                                                   |
| ------------------------ | ---------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------------------------- |
| Workspace (Organization) | `GET /organizations/{name}`                                                                          | `workspaces`                                                                | Referenced by short name in config                      |
| Board                    | `GET /boards/{id}?lists=all&labels=all&members=all&memberships=all&customFields=true&checklists=all` | `boards`, `board_members`                                                   | One request returns the board plus its nested resources |
| List                     | nested in board                                                                                      | `lists`                                                                     | `pos` is a float sort key                               |
| Card                     | `GET /boards/{id}/cards/all?attachments=true&customFieldItems=true&stickers=true&pluginData=true`    | `cards`, `card_labels`, `card_members`, `custom_field_items`, `attachments` | `all` includes archived cards                           |
| Label                    | nested in board                                                                                      | `labels`                                                                    | Cards reference them via `idLabels`                     |
| Member                   | nested in board, plus action creators                                                                | `members`                                                                   |                                                         |
| Checklist / check item   | nested in board                                                                                      | `checklists`, `check_items`                                                 | Items are embedded in the checklist JSON                |
| Custom field definition  | nested in board                                                                                      | `custom_fields`                                                             | List-type options live in `raw.options`                 |
| Custom field value       | on each card                                                                                         | `custom_field_items`                                                        | Flattened to `value_text` / `option_id`                 |
| Attachment               | on each card                                                                                         | `attachments` (+ `attachment_files` when downloaded)                        | Uploaded files need the auth header                     |
| Action                   | `GET /boards/{id}/actions?since=…` (paged by `before`, 1000/page)                                    | `actions`, view `comments`                                                  | Comments are `commentCard` actions                      |

Every current-state row keeps the full Trello JSON in `raw`, so anything we
haven't promoted to a column is still reachable:

```sql
SELECT name, json_extract(raw, '$.badges.votes') FROM cards;
```

To browse the API itself, from the saved description in `priv/`:
`treeeeeeeeeeeello spec paths boards`, `spec params /boards/{id}`,
`spec schema Card`.

## Storage layers

### 1. Ledger (append-only)

- **`object_versions`**: one row per _distinct observed state_ of an object
  (`kind`, `id`, `raw`, `content_hash`, `sync_run_id`, `observed_at`,
  `deleted`). SQLite triggers reject UPDATE and DELETE. A new row is written
  only when the content hash changes, or as a tombstone (`deleted = 1`) when an
  object disappears from a board fetch.
- **`object_heads`**: points to the latest version of each object, which makes
  change detection O(1).
- **`sync_runs`**: one row per sync with counters (requests, boards
  fetched/skipped, versions added, tombstones, actions, rate-limit wait).
- **`api_calls`**: every HTTP exchange: path, params (never credentials),
  status, attempt, latency, bytes, and the token/key rate-limit remaining.
- **`attachment_files`** and **`attachment_errors`**: downloaded files with sha256, and
  why a download failed. Kept in the ledger so a rebuild never forgets what is on disk.
- **`meta`**: the schema version.

**Change detection.** The hash covers the object's JSON with
view-dependent fields removed (`dateLastView`) and string-only arrays sorted,
because Trello returns id sets such as `idBoards` in unstable order. With
these rules, a full refetch of unchanged data produces zero new versions
(verified against live data). If you change the rules in
`normalize.hashable`, run `treeeeeeeeeeeello rebuild` to recompute head
hashes.

### 2. Current state (derived)

The normalized tables in the table above, plus two views:

- `card_overview`: card with board/list names, labels, checklist progress,
  and comment/attachment counts.
- `comments`: `commentCard` actions joined to members.

`normalize.py` is the only code that maps Trello JSON to columns.
`treeeeeeeeeeeello rebuild` wipes and regenerates these tables from
`object_heads`.

### 3. Sync cursors

`sync_state` (one row per board) stores `date_last_activity`,
`last_action_id`, `last_fetched_at`, and `last_full_sync_at`.

## Incremental sync

Trello has no "cards changed since T" endpoint. Webhooks need a public HTTPS
callback, which this tool deliberately doesn't require. So sync combines two
cheap signals:

1. **Board activity gate.** A single request lists every board in the
   workspace along with `dateLastActivity`. If a board's timestamp matches its
   cursor, the board is skipped with **no further requests**.
2. **Changed board → snapshot + action delta.** Two requests re-snapshot the
   board (board with nested resources, then all cards) regardless of card
   count. A third request fetches only actions newer than `last_action_id`,
   paginating backward with `before` when there are more than 1000. Content
   hashing then records versions only for objects that actually changed, and
   objects missing from the snapshot get tombstones.

Measured on live data:

| Scenario                                                                | Requests             |
| ----------------------------------------------------------------------- | -------------------- |
| First sync, 19 boards / 2,400 cards / 4,758 actions across 5 workspaces | ~70                  |
| Resync with nothing changed, 5 workspaces                               | 10 (2 per workspace) |
| Full refetch (`--full`) of 10 unchanged boards                          | 33, 0 new versions   |

**Known gaps (use `--full` periodically to cover them):**

- Editing an _old_ comment changes the original `commentCard` action rather
  than creating a new one, so an incremental action fetch won't see the edit.
  `--full` refetches all actions, and the new text becomes a new version.
- Boards that never had activity report `dateLastActivity: null`. They are
  still re-fetched as soon as Trello sets the timestamp.

**The state of a board** is compared on every sync, before anything is skipped, because
closing or reopening a board need not change its last activity. The listing asks for
closed boards too, in the same one request. A mirrored board missing from it is looked up
once: moved to another workspace, or (404) deleted, which records a tombstone and keeps its
history.

**Boards outside every workspace** (`other-boards`, `WorkspaceConfig.outside`) come from
`/members/me/boards`, less those in the token's own workspaces. A board there that refuses
access is reported and skipped, since it belongs to someone else.

## Attachment files

Uploaded attachment files are part of every import (`--no-attachments` or
`download_attachments = false` skips them). After each board is processed,
changed or not, every uploaded attachment without an `attachment_files`
row is downloaded. So files that were never fetched, or whose earlier
download failed or was interrupted, are picked up by the next ordinary sync.

- Downloads go through the same rate limiter, retry/backoff, and `api_calls`
  log as API requests.
- Files are written as `<name>.part` and renamed only when complete.
- A failed download is recorded in `attachment_errors` and doesn't abort the
  sync.
- `treeeeeeeeeeeello attachments [--missing]` and the `status` counts show
  which files are stored, missing, or failed.
- The auth header is sent only to `trello.com` hosts.

## Sync lock and interrupted runs

A sync holds an exclusive OS file lock (`<data_dir>/sync.lock`), so a second
concurrent sync fails immediately with `another sync is running`. The OS
releases the lock if the process dies, so a new sync that gets the lock knows
any `sync_runs` row still marked `running` belongs to a dead process. It marks
those runs `failed` ("interrupted …"), and the incremental cursors resume
from the last board that committed.

## Backups and the schedule

`backups.py` makes, lists, verifies, prunes and restores the directories in
`<data_dir>/backups/`. Each holds a copy of the store, the attachment files, and a
`manifest.json` with its kind (`scheduled`, `manual`, or `before-restore`), its
schema version, and row and file counts.

- **Create** works in `.partial-<pid>-…`, runs `quick_check` on the copy, and
  renames it last. The next backup clears what a dead process left behind.
- **Restore** takes the sync lock and an exclusive SQLite lock on the live store
  and holds both until the swap, so nothing can be written after the safety backup.
  The restored files are prepared next to the ones they replace; the swap is only
  renames, each with an undo step. The old `-wal` and `-shm` move away before the
  new store arrives, because SQLite would replay an old log into it. A live store
  too damaged to copy is kept byte for byte and marked as damaged.

`schedule.py` is a thread in the web server (started in the app's lifespan, never
read-only) that looks every 30 s for due work. Syncs go through `SyncRunner`,
backups through the job queue. Successes are read from `sync_runs` and the
manifests. Failures are kept in `<data_dir>/schedule.json`, since some leave no row
(missing credentials, a full disk). An attempt is recorded as interrupted before
it starts, so a crash also backs off. `<data_dir>/schedule.lock` lets only one of
several servers do the work.

## Schema versions

`meta.schema_version` records which `schema.sql` a store was built with.
Opening a store for writing re-applies the idempotent schema and records the
current version. Read-only commands check the version and upgrade an outdated
store first, printing a notice. `serve --read-only` never upgrades: it refuses
to start on an outdated store and says how to fix it.

## Rate limits

Trello enforces rolling windows, currently **100 requests / 10 s per token**
and **300 / 10 s per API key**, and reports them on every response through
`x-rate-limit-api-token-{interval-ms,max,remaining}` and
`x-rate-limit-api-key-*` headers. `RateLimiter`:

- keeps a local sliding window at 80% of the token max, adjusting to the
  limits the server reports;
- pauses for a full interval when any bucket's `remaining` drops to the
  reserve (default 5);
- on 429/5xx, honors `Retry-After` or backs off exponentially (up to 6
  attempts).

`treeeeeeeeeeeello calls --run N` shows the remaining headroom after each call.

## Credentials

`.env` (gitignored) holds `API_KEY` and `TRELLO_TOKEN`. The token is checked in
this order: `TRELLO_TOKEN`, `API_TOKEN`, then `API_SECRET`. Note that a
Power-Up's "Secret" is **not** a token: Trello rejects it with 401
`invalid key`. `treeeeeeeeeeeello auth-url` prints a link that grants a
read-scoped token, and `whoami` verifies the credentials. Credentials go in the
`Authorization: OAuth oauth_consumer_key=…, oauth_token=…` header, never in
URLs or logs.

## Extending

- **New Trello field worth a column:** add the column in `schema.sql`, map it in
  `normalize.py`, then `rebuild`. No refetch is needed, since the raw JSON is
  already stored.
- **New object kind:** add it to `normalize.KINDS` / `APPLY` and to the fetch
  in `sync.py`. If it's board-scoped, add it to `store.BOARD_SCOPED_KINDS` so
  deletions are tombstoned.

## Local embeddings

`embedding/` has three parts:

- **Profiles** (`profiles.py`): each profile names an official GGUF, its reference
  Hugging Face repo, a port, its context in tokens, pooling (when the model card
  requires it), and prompts per purpose (query, document, clustering). The
  prompts are copied from the model's `config_sentence_transformers.json`.
- **Runtime** (`server.py`): one `llama-server --embeddings` per profile. Batch
  and ubatch are set to the context, because llama.cpp embeds each input in a
  single ubatch and rejects over-length input rather than truncating it. It is started
  through the process registry, after the memory check. `/tokenize` gives exact
  token counts from the model's own tokenizer.
- **Reference** (`reference.py`, `reference_worker.py`): sentence-transformers
  in a separate `uv run --isolated` environment, pinned to Python 3.13 and exact
  package versions. It's used to read each model's published config and to
  check runtime vectors (`embed audit`), never for serving. The app's
  free-threaded Python can't install the reference stack's Rust tokenizer.

`plugins/vectors.py`:

- **`compose()`** builds the card text for a template.
- **`Embedder`** embeds cards through a profile (starting its server if needed). It
  only sends text that isn't already stored, and it token-counts inputs first so
  over-length ones fail loudly.
- **Storage:** vectors live in the `embeddings` cache table as float32 blobs,
  keyed by item, profile, template, purpose, and the exact source text. Search
  uses sqlite-vec's `vec_distance_cosine`, an exact scan that's fast at this
  scale. Clustering reads the blobs into NumPy.

**Sub-documents** (`plugins/subdocs.py`, `plugins/chunking.py`, table `units`,
schema v8):

- **Units:** a card becomes a head (board › list › title + labels) plus body
  sources: description, each checklist, each comment, each stored text
  attachment (`plugins/units.py`).
- **Chunking:** each source is split with the recursive structure-aware
  algorithm (LangChain's RecursiveCharacterTextSplitter separators: headings,
  code fences, rules, paragraphs, lines, sentences, words, then characters).
  It is implemented in-project because langchain-text-splitters, chonkie and
  semantic-text-splitter don't install on free-threaded CPython 3.14.
  - Spans are character offsets, so every chunk is an exact span of its
    source.
  - Sizes come from the profile's tokenizer (llama-server `/tokenize`). The
    budget is min(chunker size, context − longest prompt − 16).
  - No overlap.
  - Body chunks carry a "board › list › title" header so a comment like
    "sounds good" keeps its context.
- **Storage:** rows are a cache per (profile, chunker), rebuilt for a card
  when its sources or the chunking parameters change. The chunk is embedded as
  template `U:<chunker>`, with `item_key` = unit key and `card_id` = parent.
- **Pooling:** card vectors are named templates:
  - `U-mean`: the mean of the unit-normalised chunk vectors.
  - `U-head`: ½ head + ½ normalised body mean.
  - An optional `/<chunker>` suffix picks the chunker.
  - Pooled rows have no model call. `models verify` recomputes each from its
    member vectors.
- **Measured on 1,890 open cards:**
  - Gemma's 3 over-context cards are now embedded.
  - Per profile: about 1,890 heads, 91 description chunks (up to 8 per card),
    161 checklist, 58 comment and 250–280 attachment chunks (up to 37 per
    attachment).
  - No chunk exceeds 512 tokens.
  - 0 verification mismatches across 43,056 embedded and 22,680 pooled vectors.
- **U-max (MaxP retrieval,** `semantic.Ranker`**):** not a card vector, so
  search, similar cards and eval accept it but clustering doesn't.
  - Every sub-document is ranked against the query (sqlite-vec cosine over the
    `U:md512` document vectors), and a card scores its best chunk.
  - Hits carry `subdocs.matched_view`: kind, chunk index, span, tokens and body
    text.
  - For similar cards, the anchor's U-mean vector is the query.
  - Search, similar cards and eval all rank through `Ranker`, prepared once
    per profile × strategy.
  - Example: "why did the nightly backup fail" put the card holding that
    order-error log first for all three models, each matching a log chunk
    inside its description.
- **Explorer "points = sub-documents":** one point per chunk (clustering
  vectors), linked to the parent card. Topics are named from chunk bodies
  (head chunks by the card title), never from the "board › list › title"
  context line, which would otherwise name every cluster after its board.

**Invalid vectors are never stored; embedding recovers from them.**

- **Rejecting:** `ModelClient.embed` raises `InvalidVectors` when any
  returned vector holds null, NaN or infinite values. The response stays in
  `model_calls`.
- **Recovering:** `Embedder._embed_batch` throws the vectors away, restarts
  the model server (`server.restart`) and retries the batch. If the batch is
  still invalid, it sends the inputs one at a time, restarting after any
  failure. An input that never comes back valid is skipped and logged, and
  pooled card vectors use only the chunks that have valid vectors. Every step
  shows in the job's progress and the server log.
- **Cause** (llama.cpp build 11165, Metal): after a very long input, about
  5,000 tokens, the GPU backend returns NaN for the requests that follow.
  - A fresh server embeds the same inputs correctly, and so does the CPU
    (`-ngl 0`).
  - The prompt cache, slot count, unified KV and flash attention are not the
    cause (tested with `--server-arg`).
  - Only `U-mean/md` (chunks as large as the context) sends inputs that long.
    With recovery, its Qwen run completes: all 2,179 chunks valid, none
    skipped, 0 verification mismatches.
  - The GPU vectors stored before the failure match CPU replays (cosine
    ≥ 0.9994).
- **Diagnostics:** `models replay ID [--split] [--no-batch] [--only 11,0,10]
[--compare]` re-sends a recorded call exactly and reports which inputs come
  back invalid, alone or in the batch, and how close they are to the recorded
  vectors. Profiles accept `server_args = [...]` for permanent llama-server
  flags, and `embed serve --server-arg` for experiments; the log records the
  exact command of every start.

`models.py` (`ModelClient`) is the only code that talks to a model endpoint. It
writes every request and response verbatim to `model_calls` (Authorization
redacted), linked to the plugin run and the cards included.

**How bodies are stored** (schema v11, `storage.py`). A request or response body is
TEXT, or a BLOB holding the same text zlib-compressed. Read one in Python with
`models.body_text(value)` and in SQL with `body_text(column)`, a function
registered on every connection the app opens. `request_bytes` and
`response_bytes` hold the size of the text, so listings need not decompress
anything.

- **New calls** are compressed when recorded (bodies under 512 bytes stay text):
  about 7 ms for a 250 kB embedding response, which shrinks to 42%.
- **Older calls** are compressed by `storage compact`: batches of about 4 MB,
  compressed and checked outside the write lock, each stored in its own short
  transaction. The rows themselves say what is left to do, so an interrupted run
  simply continues.
- **The table stays append-only.** Its update trigger is never dropped for this.
  It compares every other column and the decoded text of both bodies, and lets
  an update through only if all are equal, whoever sends it. A connection
  without `body_text` cannot update the table at all. A new column of
  `model_calls` must be added to that trigger; a test checks each one.
- **Measured** on 4,900 synthetic calls (1.25 GB; `STORAGE_BENCH_CALLS=4900
pytest -s -k large_store`): compacted to 0.53 GB in 40 s while another
  connection wrote continuously and never waited more than 20 ms; vacuumed in
  2 s; the size breakdown takes 0.2 s.

**Topic clustering** (`plugins/topics.py`) follows BERTopic's documented
pipeline (https://maartengr.github.io/BERTopic/algorithm/algorithm.html):

1. Reduce dimensionality with UMAP (BERTopic's documented settings:
   n_neighbors=15, min_dist=0.0, cosine metric; seeded) to 16 components.
   UMAP keeps local neighbourhoods dense, which density clustering needs.
   numba ships free-threaded wheels since 0.67, so UMAP now installs here; PCA
   remains an option.
2. Cluster with HDBSCAN: `min_cluster_size=15`, `min_samples=1`,
   `cluster_selection_method="eom"`. Outliers are kept apart unless
   `reassign_outliers` is set.
3. Name topics with c-TF-IDF over each topic's titles, with URLs and stop words
   removed.

**Choosing clustering settings.** `cluster sweep` runs every setting in a grid
on the same card vectors and records them (`cluster_sweeps`, append-only). The
grid covers:

- PCA 5/10/16/32, the full space, and UMAP 5/10/16;
- `min_cluster_size` 5/8/15;
- `min_samples` 1/3/5/default;
- `leaf`/`eom`;
- k-means with k = 8/15/25.

Each setting records clusters, noise %, largest cluster %, cosine silhouette,
NMI with Trello lists, and stability (mean ARI against 3 runs on 80%
subsamples). scikit-learn has no DBCV. `cluster sweeps` lists the most stable
settings within noise and largest-cluster limits; `/explore` shows the table
and a noise-versus-stability chart and loads any setting on the map. Sources:

- HDBSCAN parameter selection
  (https://hdbscan.readthedocs.io/en/latest/parameter_selection.html):
  `min_samples` defaults to `min_cluster_size`, and "the larger the value … the
  more conservative the clustering – more points will be declared as noise".
- BERTopic outlier reduction
  (https://maartengr.github.io/BERTopic/getting_started/outlier_reduction/outlier_reduction.html).

Measured on 1,890 open cards with U-mean vectors (sweeps #4, #6, #8):

| setting                                          | model                  | clusters     | noise               | largest           | stability          |
| ------------------------------------------------ | ---------------------- | ------------ | ------------------- | ----------------- | ------------------ |
| old default: PCA 16, min 8, samples = min, leaf  | qwen3 / gemma / bge-m3 | 21 / 24 / 24 | 75.5 / 58.4 / 60.2% | 2.5 / 9.2 / 9.2%  | 0.61 / 0.75 / 0.75 |
| **new default: UMAP 16, min 15, samples 1, eom** | qwen3 / gemma / bge-m3 | 37 / 29 / 42 | 15.6 / 3.3 / 12.8%  | 9.7 / 18.6 / 9.6% | 0.55 / 0.80 / 0.50 |

What the sweep showed:

- **PCA cannot fit this data.** No PCA setting got noise under about 30%
  unless `eom` collapsed most cards into one cluster (57–90%). The old default
  was stable only because it clustered the dense 25–40% of cards and left the
  rest as noise.
- **`min_samples` matters.** Lowering it from the default (= min size) to 1
  cut noise sharply in every reduction, as the HDBSCAN docs predict.
- **Some instability is inherent.** Stability 0.5–0.8 means the core topics
  reproduce, but the edges move between subsamples. 97% of cards are
  title-only, and no setting reached both low noise and stability above 0.8.
- **Reading the clusters** (bge-m3, UMAP 10, min 15, samples 1, eom) found
  most coherent:

  - server infrastructure
  - release planning
  - the interview process
  - bug reports
  - articles to write
  - recipes
  - travel plans

  A few were mixed.

- **Context shapes clusters.** Title-only vectors (T0; sweeps #5, #7, #9)
  cluster far less stably with the same setting: 0.10–0.28 stability and
  silhouette about 0.05 (qwen3 0.21 at 16 dims). Their NMI with Trello lists
  is lower too (0.50–0.59 against 0.66–0.77). The "board › list › title" header
  in the vectors carries real structure, and part of it is the lists
  themselves.
- **Most of it was the boards.** Clusters built on U-mean were mostly single
  boards, although the largest board holds only 35% of open cards:

  | model  | clusters ≥ 90% one board (U-mean) | (U-mean/md512c) | median top-board share | unclustered |
  | ------ | --------------------------------- | --------------- | ---------------------- | ----------- |
  | qwen3  | 21 of 33                          | 4 of 39         | 0.94 → 0.60            | 169 → 327   |
  | gemma  | 30 of 38                          | 4 of 34         | 1.00 → 0.70            | 160 → 391   |
  | bge-m3 | 39 of 42                          | 5 of 34         | 1.00 → 0.65            | 242 → 580   |

  In one example, a "travel / recipes / tools" cluster was the whole
  "Odds & Ends" board: seven unrelated lists. Short cards are mostly
  their "board › list ›" header, so the header decides where they land.

  - `md512c` chunks carry the card's own context only: the head is the title
    (+ labels), and body chunks are headed by the title.
  - Its clusters read as topics across boards: cooking from three boards,
    travel from two, media uploading, persistence/keyspace,
    interviews, earnings moves, tweet-link collections.
  - The cost is more unclustered cards and lower cohesion, partly because the
    shared header had made same-board cards look artificially alike.
  - **Sweeps on md512c** (copy of the live store, 195 settings × 3 models)
    show topical structure is weaker than board structure. Much of U-mean's
    stability (0.5–0.8) was boards being trivially stable. With content-only
    vectors, UMAP 16 / min 15 / samples 1 / eom gives 39/34/34 clusters,
    17/21/31% unclustered, largest 22/26/11% and
    stability 0.46/0.61/0.31. Within the noise and largest-cluster limits,
    no setting exceeds about 0.35, and k-means reaches 0.40–0.46 only by
    forcing every card into a group.
  - **Default:** clustering (explorer, topic boards, sweeps) uses
    `U-mean/md512c` (`subdocs.CLUSTER_TEMPLATE`), because clusters should
    answer "what are these about", not "which board is this on". Retrieval
    (search, U-max) keeps location-aware `md512` chunks, where board and list
    help match queries. Both remain selectable.

- **Explaining clusters** (`explore.explain`; the explorer's "from" column and
  its panel under the map). Each cluster reports:
  - its top lists and boards with shares, and how many lists it spans (a
    cluster that is ~100% one board may be grouping by location);
  - its three most typical cards (nearest the centroid in the model's space)
    and cohesion (their mean cosine to it);
  - its terms with the share of members containing each.
- **Names** (`topics.topic_terms`) are class-based TF-IDF over _documents_: a
  term's weight is the share of members containing it × log(1 + N / df).
  - With raw word counts, one long description (a log, an essay) named whole
    clusters of short cards, e.g. "error / line / trace".
  - Card mode names from title + description; sub-document mode from chunk
    bodies.
  - Clusters of bare links are named by the sites they link to.

**Cluster explorer** (`plugins/explore.py`) runs `topics.cluster` exactly as
topic boards do. Clusters come from the model space; the 2-D projection (PCA or
t-SNE with cosine metric, cached per vector set) is only a view. A read-only
server never embeds: it maps stored `clustering` vectors and reports cards
without one. The compare view clusters the cards every profile could embed and
reports pairwise adjusted Rand index. HDBSCAN outliers count as one label, so
k-means gives the fairer comparison. On 1,890 open cards with T3 and k-means
k=8, agreement was 0.43–0.58; with HDBSCAN `eom`, bge-m3 formed 4 clusters
while the other two models formed 18 and 24.

Earlier embeddings-cache layouts were replaced through `store.MIGRATIONS`,
which may only drop caches, never ledger or ground-truth tables.

## Plugins and synthetic workspaces

`plugins/` is a third layer on top of ground truth (the mirror plus local
ops). It reads through the `eff_*` views and writes only to its own
tables (`plugins/schema.sql`). Triggers block UPDATE and DELETE on results, placements,
pins and recorded model calls.

- **Plugin** (`plugins/base.py`): `name`, `version`, `kind` (`selector`,
  `scorer` or `classifier`), `params_schema()`, and `run(ctx, params) → [Result(card_id,
value, reason, detail)]`. Plugins never write. `PluginContext` provides
  the in-scope card rows (`plugins/cards.py`: effective state plus list,
  board, labels, and checklist/comment/attachment counts), a connection, and
  the `as_of` clock the run is pinned to.
- **Discovery** (`plugins/runner.py`): built-ins plus the entry-point group
  `treeeeeeeeeeeello.plugins`; an entry-point plugin with the same name
  replaces the built-in.
- **Provenance:** each run appends a `plugin_runs` row recording plugin,
  version, canonical params (including `as_of`), params hash, scope, and
  the input snapshot `input_seq = max(object_versions.seq)` and
  `input_op = max(local_ops.id)`. It also appends one `plugin_results` row
  per card, with a human-readable `reason` and a JSON `detail` breakdown.
- **Synthetic workspaces** (`plugins/synthetic.py`): TOML definitions are
  versioned in `synthetic_definitions`; redefining with identical text is a
  no-op. A build does the following:

  1. loads the scope,
  2. applies each `[[select]]` in turn (AND; `negate` excludes),
  3. scores what remains with `[score]`,
  4. orders and limits,
  5. classifies with `[classify]`, after the limit, so a model is asked only about cards
     that are shown,
  6. groups by `group_by`,
  7. records the build in `synthetic_builds` and appends `synthetic_placements` rows carrying the combined reason.

  Plugin runs made during a build carry its `build_id`, so every placement
  can be traced to the runs and inputs behind it.

- **Pins** (`plugins/pins.py`, table `synthetic_pins`): an append-only log of "this card
  goes in that column", newest row wins, an empty column takes the pin off. Builds never
  see them. `placements()` lays them over the recorded placements when a board is read, so
  a pin needs no rebuild, survives every rebuild, and taking it off shows the rules' own
  choice again.
- **Categories** (`plugins/categorize.py`): `llm.categorize` sends cards in small batches
  with a JSON schema that admits only the given names. Each answer is still checked, and a
  card without a valid one is asked about alone. Answers are kept in `classifications` per
  card, exact text, and model plus instructions, and stored after every batch, so an
  interrupted run resumes.
- **Same powers in the terminal and on the web:** versions, diffs, retiring and
  pins live in `plugins/synthetic.py`, topics in `plugins/curation.py`, saving
  an explorer view in `explore.save_board`, and running a plugin by hand in
  `plugins/scoped.py`; commands and routes only call them. Retiring adds a
  version with `retired = true`, so it needs no table of its own.

- **Web:** `/s/{name}` renders the latest build as columns of real card
  tiles, each with its reason; clicking one opens the real card's panel. Dragging one
  pins it. `POST /s/{name}/build`
  rebuilds (blocked in read-only mode).

## Local edit layer

Local edits (`local.py`, `local_schema.sql`) live in the same database, but
the two sides never write to each other: sync and `rebuild` don't touch
`local_*` tables, and local edits don't touch mirror tables.

- **`local_ops`** is append-only (enforced by triggers) and is the source of
  truth. Op types: `create_card`, `update` (card name, description, closed,
  list, pos; check item state), `note`, and `revert`. Each `update` records
  `base`, the mirror's values for those fields when the edit was made.
- **`local_patches`** is derived. After every write it's refolded from the
  non-reverted ops into one JSON patch per object.
- **`eff_cards` / `eff_check_items`** are views that put patches on top of the
  mirror, plus local-only cards (`local-…` ids). `eff_cards` is where "open" is decided:
  `is_open` needs the card, its list and its board to be open; `board_closed` marks cards
  out of reach, which count as neither open nor archived; `open_on_board` ignores the
  board's state, for a report or page about that board itself.
- **`local_changes`** lists patched objects that still differ from Trello; an edit undone
  by hand does not. Every "changed locally" count reads it.
- Views carry no version. `ensure_layer()` compares their stored text with this version's
  and recreates them when they differ.
- **Pending changes** compare each patched field with the current mirror. When
  the mirror no longer equals `base`, the change is flagged `trello_moved`,
  meaning Trello changed that field after the local edit, which is a
  potential conflict.
- **Undo** appends a `revert` op; nothing is ever deleted. `reset` reverts
  every active op on one object.

Card moves use Trello's float `pos`: a dropped card gets the midpoint of its
new neighbours, half the first card's pos at the top, or last + 65536 at the
bottom.

CLI: `local pending|ops|edit|tick|untick|add|note|bulk|undo|revert|reset`. The web
UI uses the same `LocalLayer` API, and both apply one step to many cards through
`bulk.py`.

## Web UI

```
browser ── htmx (hx-get/hx-post, HX-Trigger events) ──▶ FastAPI (web/app.py, web/routes/)
   │  SortableJS drop → POST /c/{id}/move                    │
   │                                                          ├─ web/views.py  read models over eff_* views
   ◀── server-rendered Jinja2 partials (web/templates) ───────┤─ LocalLayer    every write → local_ops
                                                              ├─ SyncRunner    background read-only sync
                                                              └─ JobQueue      background jobs (jobs.py)
```

**Where the code lives.**

- `web/app.py` only assembles the app: startup checks, middleware, template
  filters, the error handler, and the route areas.
- `web/routes/<area>.py` holds one area's routes and the helpers only it uses.
  Each module has `register(app, web)`. To add an area, write the module and
  list it in `AREAS` in `web/routes/__init__.py`. Starlette takes the first
  route that matches, so two routes that can match the same request belong in
  one module, the more specific one first.
- `web/deps.py` is what areas share: the `Web` context (config, live hub, job
  queue, sync runner, metrics, templates, and helpers such as `render`,
  `job_json` and `submit_build`), and `DB`, the per-request connection plus
  `LocalLayer`.
- `history.py` (outside `web/`) reads the version ledger: field and text diffs,
  one object's versions, and recent versions by kind, board or run.
- `operations.py` (outside `web/`) is the registry of operator actions: health
  checks, checkpoint, backup, rebuild, and starting or stopping embedding
  servers, measuring and compacting the store, testing the chat model. It knows nothing
  about FastAPI or jobs: `web/routes/ops.py` runs an `Operation` as a job, and
  `commands/ops.py` runs it in the terminal.
- `model_tools.py`, `embedding/tools.py` and `chat.py` hold what the CLI and the
  web both offer about models: verify, replay, coverage, audit, chat status and
  test. The commands and `web/routes/models.py` only call them.

**Jobs** (`jobs.py`). Heavy work never runs inside a request. Two failures
forced this, both reproduced on a copy of a live store:

- two explorer requests ran UMAP concurrently, and numba's workqueue layer
  aborted the whole server process;
- chunking held a write transaction open while it tokenized every card over
  HTTP, so other writers got "database is locked".

How the queue works:

- **Three lanes.** `model`, `compute` and `ops` each have one worker thread that runs its
  jobs in submission order, so a search never waits behind a long clustering run. Across
  lanes, writes are short transactions with a busy timeout, chunking writes once after all
  tokenizing is done, and UMAP takes a process-wide lock, so numba is never re-entered.
- **Submitting.** A route submits `(kind, key, title, fn)`. The key holds the
  parameters and the card-input snapshot (max `object_versions.seq`, max
  `local_ops.id`), so identical requests share one job. Stored vectors are
  left out of the key: a job that embeds cards must not invalidate its own
  result.
- **Progress.** Job functions get their own connection and a
  `progress(message, done=None, total=None)` callback. The same convention
  runs through `Embedder`, `subdocs.build`, `explore`, `semantic`, `sweep` and
  synthetic builds; `jobs.nested` folds per-model progress into one
  percentage.
- **Cancelling.** A queued job is dropped. A running job raises `Cancelled` at
  its next progress step, and work already committed (embedded batches) is
  kept.
- **Web side:**
  - JSON endpoints answer 202 `{job}` until the job is done, and the page polls
    `/jobs/{id}.json` (`jobFetch` in app.js). `/jobs/list.json` lists them all, for
    the `jobs` commands.
  - htmx fragments render `_job_wait.html`, which re-requests itself every
    second.
  - The top-bar badge polls `/jobs/badge`, and `/jobs` and `/jobs/{id}` show
    every step and traceback.
  - Status polls are filtered out of the access log.
- **Server log.** Job start, progress (at most every 2 s), completion,
  cancellation and failure (with traceback) go to the `treeeeeeeeeeeello`
  logger, on stderr and in `data/logs/server.log` (rotating).
- **Errors.** Unexpected request errors are logged with a traceback and a
  short error id. The response is JSON `{detail, error_id}` or the
  `_error.html` fragment. app.js shows it in place and as a toast that stays
  until dismissed.

- **Server-rendered.** Every interaction returns an HTML partial; client
  state is only what's in the DOM. `static/app.js` just turns drag gestures
  into POSTs and manages the side panel.
- **Events.** Writes answer with `HX-Trigger`. `localChanged` refreshes the
  pending-changes badge; `boardChanged` makes `#columns` re-fetch itself with
  the current filters (the horizontal scroll position is kept). Card edits
  also swap the board tile out-of-band, so the board updates without a
  refetch.
- **Connections.** Schema DDL runs once in `create_app`. Each request opens
  its own connection with a 30 s busy timeout, which lets web edits and a
  background sync share the WAL-mode database.
- **Vendored assets** (`static/vendor/`, versions in `VERSIONS.txt`): htmx
  2.0.11, SortableJS 1.15.7, and KaTeX 0.19.1, so there's no build step and it
  works offline.
- **Markdown** (`markdown.py`) is rendered server-side: CommonMark with
  tables, strikethrough, task lists, and autolinks; raw HTML is escaped.
  Fenced code is highlighted with Pygments (`highlight.py`). TeX math becomes
  `.math` elements, which KaTeX typesets in the browser. `\( \)` and `\[ \]`
  are always math; `$ $` is math only in attachment files, because card text
  uses `$` for currency. Trello-sourced text first has Trello's editor
  escaping removed (`\## Title` → `## Title`).
- **Attachments** (`attachments.py`) are served only from local files
  recorded in `attachment_files`. The viewer classifies each file as
  markdown, image, pdf, text, or binary. Types that could run script in the
  app's origin (HTML, SVG, XML, JS) are served as `text/plain` with a
  `sandbox` CSP and `nosniff`.

**Live TSX/JSX** (`web/runner.py`, `templates/runner.html`): the viewer's Run
tab loads `/a/{id}/run` into an `<iframe sandbox="allow-scripts">`. Without
`allow-same-origin` the frame gets an opaque origin, so it can't read the app's
DOM, cookies, or API. Its CSP allows only esm.sh and jsdelivr, and there's no
`connect-src` for this server. Inside the frame:

1. Sucrase (loaded on demand) transpiles TypeScript and JSX with the
   automatic runtime.
2. `react` and `react-dom` are pinned through an import map. Every other bare
   import is rewritten to `esm.sh/<pkg>?external=react,react-dom`, so any npm
   package works and all of them share one React.
3. Tailwind's browser runtime styles `className`s.
4. The default export, or else the first capitalized export, is mounted
   inside an error boundary.

Transpile, import, and render failures are shown in the frame and posted to
the parent, which puts them in the status bar and a toast. Runtime versions
are pinned in `runner.py`.

**Read-only mode** (`serve --read-only`) guards against changes in three
independent places:

1. HTTP middleware answers every non-GET/HEAD/OPTIONS request with 403
   before it reaches a route. That covers edits, reverts, and "Sync now".
2. Request connections use SQLite `mode=ro`, so a write fails in the
   database even if a code path slips through.
3. Startup performs no DDL; an outdated store is refused, not upgraded.

The client shows a 🔒 badge and renders no edit controls (forms, add-card,
checkbox toggles, revert, and sync are omitted), and drag-and-drop is off.
Browsing, filtering, the attachment viewer, audit, and deep links all work
as usual.

Every route with its purpose is in [REFERENCE](REFERENCE.md#web-addresses).

## Retrieval evaluation

`plugins/evaluation.py` uses pooled relevance judgments, as in TREC, with a BM25
baseline, as in BEIR. Queries are in `eval_queries`, runs in `eval_runs`.

1. Every strategy (profile × template, plus BM25) ranks all open cards for each
   query, and its top k is stored per run (`eval_results`).
2. The pool for a query is shown blind, in a stable pseudo-random order.
3. Grades (0/1/2) are appended to `eval_judgments`; the latest grade per
   (query, card) counts.
4. `metrics()` computes recall@10, MRR and nDCG@10 per strategy, counting
   unjudged results as not relevant. It also reports how much of each strategy's
   top 10 is judged, and coverage (cards skipped because they exceed a model's
   context: never truncated).

## Recorded model calls

Every request to a model goes through `models.ModelClient`, which writes a `model_calls`
row before the answer is used: address, headers with the key redacted, the exact body
sent, the exact body received, status, time and tokens. `model_call_cards` links it to
each card whose text it held. Bodies over 512 bytes are stored compressed; read them with
`models.body_text()`, or `body_text(column)` in SQL. The update trigger compares every
column and the decoded text, so compaction can change how a body is stored and nothing
else.

## Starting models safely

`resources.py` answers one question: may this model start now? It says no when

- the full size of the model's files plus 2 GB would not leave the reserve free (10% of
  memory, or `memory_reserve_gb`);
- the system reports memory pressure;
- the model is a chat model and another model server already holds more than 4 GB,
  whoever started it.

Available memory is what macOS can hand out without swapping: free pages plus file cache,
less the model files other servers have mapped. A busy model's pages move from the cache to
wired memory, so they are not subtracted twice.

`chat.py` attaches to the server at `base_url` when one answers, and never stops it.
Otherwise it starts `[models.server]`. Two file locks let several processes share that
server: one is held while deciding to start or stop, the other, shared, while using it.
The last user stops it. Loading is aborted if memory pressure becomes critical.

## Processes

`procs.py` keeps one registry per machine user, not per data dir, so nothing is started
and forgotten. A record holds the pid, process group, port, owner, log and start time, and
counts only while that pid still runs the recorded program. `spawn()` returns once the
process is healthy, or stops it again and reports the end of its log. A port held by a
stranger is refused, never cleared. A model server is recognised as ours by where its log
goes, not by its command line, so another project's server is never claimed.
