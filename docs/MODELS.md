# Models: search by meaning, topics, categories

Optional. Everything runs on your machine through
[llama.cpp](https://github.com/ggml-org/llama.cpp), starts only when memory allows
it, and every request and response is recorded.

- [Local embeddings](#local-embeddings)
- [The cluster explorer](#the-cluster-explorer)
- [Which search works best: evaluation](#which-search-works-best-evaluation)
- [Categorizing with a chat model](#categorizing-with-a-chat-model)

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

## The cluster explorer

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

## Which search works best: evaluation

Search ranks cards with several models and several ways of reading a card. Which is
best depends on your cards, so it is measured on your own judgments:

```sh
uv run treeeeeeeeeeeello eval seed              # starter queries, only if you have none
uv run treeeeeeeeeeeello eval add "roof repair quotes"
uv run treeeeeeeeeeeello eval run               # rank every open card with every strategy
uv run treeeeeeeeeeeello eval grade             # 0 not relevant, 1 partly, 2 relevant; one key each
uv run treeeeeeeeeeeello eval progress
uv run treeeeeeeeeeeello eval metrics           # recall@10, MRR and nDCG@10 per strategy
uv run treeeeeeeeeeeello eval metrics --by-query
```

Grading is blind: you never see which strategy found a card. Grades are kept across
runs. `/eval` does the same in the browser. Metrics say how many queries they rest on;
below 25 graded queries, treat differences between strategies as hints. For scripts,
`eval candidates` lists what to grade and `eval judge QUERY CARD GRADE` records it.
`eval retire` leaves a query out without deleting its grades.

## Categorizing with a chat model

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

