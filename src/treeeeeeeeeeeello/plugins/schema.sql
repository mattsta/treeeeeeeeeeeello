-- Plugin & synthetic workspace layer. Reads ground truth (mirror + local ops)
-- through the eff_* views; writes only here. Every table is append-only:
-- results are never updated, a re-run or rebuild adds new rows.
--
-- Provenance: each plugin run and synthetic build records the input snapshot
-- it saw, input_seq = max(object_versions.seq) and input_op = max(local_ops.id),
-- so any result can be traced to (and reproduced against) exact inputs.

CREATE TABLE IF NOT EXISTS plugin_runs (
    id           INTEGER PRIMARY KEY,
    plugin       TEXT NOT NULL,
    version      TEXT NOT NULL,
    kind         TEXT NOT NULL,              -- selector | scorer
    params       TEXT NOT NULL,              -- JSON, canonical
    params_hash  TEXT NOT NULL,
    input_seq    INTEGER,
    input_op     INTEGER,
    scope        TEXT NOT NULL,              -- JSON: board ids / status the run covered
    build_id     INTEGER,                    -- set when run as part of a synthetic build
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
    error        TEXT,
    cards_in     INTEGER,
    rows_out     INTEGER
);

-- One row per card a plugin produced output for. For selectors value is 1
-- (selected); for scorers the score. `reason` is human-readable provenance.
CREATE TABLE IF NOT EXISTS plugin_results (
    run_id   INTEGER NOT NULL REFERENCES plugin_runs(id),
    card_id  TEXT NOT NULL,
    value    REAL NOT NULL,
    reason   TEXT NOT NULL,
    detail   TEXT,                           -- JSON: per-component breakdown
    PRIMARY KEY (run_id, card_id)
);

-- Synthetic workspace definitions (TOML). A redefinition appends a version;
-- the latest per name is current.
CREATE TABLE IF NOT EXISTS synthetic_definitions (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    toml        TEXT NOT NULL,
    toml_hash   TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS synthetic_definitions_name ON synthetic_definitions(name, id);

CREATE TABLE IF NOT EXISTS synthetic_builds (
    id             INTEGER PRIMARY KEY,
    definition_id  INTEGER NOT NULL REFERENCES synthetic_definitions(id),
    name           TEXT NOT NULL,
    built_at       TEXT NOT NULL,
    input_seq      INTEGER,
    input_op       INTEGER,
    cards_in       INTEGER NOT NULL,
    cards_placed   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS synthetic_builds_name ON synthetic_builds(name, id);

CREATE TABLE IF NOT EXISTS synthetic_placements (
    build_id   INTEGER NOT NULL REFERENCES synthetic_builds(id),
    list_name  TEXT NOT NULL,
    list_pos   INTEGER NOT NULL,
    card_id    TEXT NOT NULL,
    pos        INTEGER NOT NULL,
    score      REAL,
    reason     TEXT NOT NULL,
    PRIMARY KEY (build_id, card_id)
);

-- Cards a person put in another column of a rule-defined board (plugins/pins.py).
-- The newest row per board and card counts; list_name NULL takes the pin off.
CREATE TABLE IF NOT EXISTS synthetic_pins (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    card_id    TEXT NOT NULL,
    list_name  TEXT,
    actor      TEXT NOT NULL,
    at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS synthetic_pins_card ON synthetic_pins(name, card_id, id);
CREATE TRIGGER IF NOT EXISTS synthetic_pins_no_update BEFORE UPDATE ON synthetic_pins
BEGIN SELECT RAISE(ABORT, 'synthetic_pins is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_pins_no_delete BEFORE DELETE ON synthetic_pins
BEGIN SELECT RAISE(ABORT, 'synthetic_pins is append-only'); END;

CREATE TRIGGER IF NOT EXISTS plugin_results_no_update BEFORE UPDATE ON plugin_results
BEGIN SELECT RAISE(ABORT, 'plugin_results is append-only'); END;
CREATE TRIGGER IF NOT EXISTS plugin_results_no_delete BEFORE DELETE ON plugin_results
BEGIN SELECT RAISE(ABORT, 'plugin_results is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_placements_no_update BEFORE UPDATE ON synthetic_placements
BEGIN SELECT RAISE(ABORT, 'synthetic_placements is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_placements_no_delete BEFORE DELETE ON synthetic_placements
BEGIN SELECT RAISE(ABORT, 'synthetic_placements is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_definitions_no_update BEFORE UPDATE ON synthetic_definitions
BEGIN SELECT RAISE(ABORT, 'synthetic_definitions is append-only'); END;

-- ------------------------------------------------------------- model calls ---
-- Every request to a model endpoint, verbatim: the full JSON body sent and the
-- full JSON body received. Only the Authorization header is redacted. Nothing
-- a plugin sends to a model is ever hidden.
--
-- A body is stored as text, or as a BLOB holding that text zlib-compressed; read it
-- with body_text(), a function on every connection the app opens (store.py).
-- request_bytes and response_bytes are the size of the text itself, NULL on old rows
-- still stored as text (use octet_length then).
CREATE TABLE IF NOT EXISTS model_calls (
    id                 INTEGER PRIMARY KEY,
    run_id             INTEGER REFERENCES plugin_runs(id),
    at                 TEXT NOT NULL,
    purpose            TEXT NOT NULL,          -- e.g. "embed", "categorize batch 3/12"
    method             TEXT NOT NULL,
    url                TEXT NOT NULL,
    model              TEXT,
    request_headers    TEXT NOT NULL,          -- JSON, Authorization redacted
    request_body       TEXT NOT NULL,          -- JSON exactly as sent
    status             INTEGER,
    response_body      TEXT,                   -- raw response text exactly as received
    error              TEXT,
    duration_ms        REAL,
    prompt_tokens      INTEGER,
    completion_tokens  INTEGER,
    request_bytes      INTEGER,
    response_bytes     INTEGER
);
CREATE INDEX IF NOT EXISTS model_calls_run ON model_calls(run_id);

-- Which cards' content went into each call.
CREATE TABLE IF NOT EXISTS model_call_cards (
    call_id  INTEGER NOT NULL REFERENCES model_calls(id),
    card_id  TEXT NOT NULL,
    PRIMARY KEY (call_id, card_id)
);
CREATE INDEX IF NOT EXISTS model_call_cards_card ON model_call_cards(card_id);

-- Append-only, with one exception: a body may change how it is stored, never what it
-- says. The trigger itself decodes both sides and compares every other column, so the
-- rule holds for any code. A connection without body_text() can update nothing at all.
CREATE TRIGGER IF NOT EXISTS model_calls_no_update BEFORE UPDATE ON model_calls
WHEN NEW.id IS NOT OLD.id
  OR NEW.run_id IS NOT OLD.run_id
  OR NEW.at IS NOT OLD.at
  OR NEW.purpose IS NOT OLD.purpose
  OR NEW.method IS NOT OLD.method
  OR NEW.url IS NOT OLD.url
  OR NEW.model IS NOT OLD.model
  OR NEW.request_headers IS NOT OLD.request_headers
  OR NEW.status IS NOT OLD.status
  OR NEW.error IS NOT OLD.error
  OR NEW.duration_ms IS NOT OLD.duration_ms
  OR NEW.prompt_tokens IS NOT OLD.prompt_tokens
  OR NEW.completion_tokens IS NOT OLD.completion_tokens
  OR body_text(NEW.request_body) IS NOT body_text(OLD.request_body)
  OR body_text(NEW.response_body) IS NOT body_text(OLD.response_body)
  OR (NEW.request_bytes IS NOT OLD.request_bytes
      AND NEW.request_bytes IS NOT octet_length(body_text(NEW.request_body)))
  OR (NEW.response_bytes IS NOT OLD.response_bytes
      AND NEW.response_bytes IS NOT octet_length(body_text(NEW.response_body)))
BEGIN SELECT RAISE(ABORT, 'model_calls is append-only'); END;
CREATE TRIGGER IF NOT EXISTS model_calls_no_delete BEFORE DELETE ON model_calls
BEGIN SELECT RAISE(ABORT, 'model_calls is append-only'); END;


-- Cached model classifications: reused while the card text, the categories,
-- the prompt and the model are all unchanged.
CREATE TABLE IF NOT EXISTS classifications (
    card_id    TEXT NOT NULL,
    key_hash   TEXT NOT NULL,                  -- hash of model + prompt + categories
    text_hash  TEXT NOT NULL,
    label      TEXT NOT NULL,
    call_id    INTEGER REFERENCES model_calls(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (card_id, key_hash, text_hash)
);

-- ------------------------------------------------------------- embeddings ---
-- A cache: one vector per (item, profile, template, purpose, exact text).
-- item_key is a card id (card-level text under a template) or a unit key.
-- `prefix` is the model's published prompt used; `text_hash` covers
-- prefix + text exactly as sent, so `models verify` can match each vector to
-- its verbatim response in model_calls. Vectors are float32 (sqlite-vec).
CREATE TABLE IF NOT EXISTS embeddings (
    id          INTEGER PRIMARY KEY,
    item_key    TEXT NOT NULL,
    card_id     TEXT NOT NULL,
    profile     TEXT NOT NULL,
    template    TEXT NOT NULL,
    purpose     TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    text_hash   TEXT NOT NULL,
    prefix      TEXT NOT NULL,
    dims        INTEGER NOT NULL,
    vector      BLOB NOT NULL,
    call_id     INTEGER REFERENCES model_calls(id),
    created_at  TEXT NOT NULL,
    UNIQUE (item_key, profile, template, purpose, source_hash)
);
CREATE INDEX IF NOT EXISTS embeddings_lookup ON embeddings(profile, template, purpose, item_key);

-- ---------------------------------------------------------- retrieval eval ---
-- Queries and the user's relevance judgments (append-only; the latest judgment
-- per (query, card) counts), plus each strategy's ranked results per eval run.
CREATE TABLE IF NOT EXISTS eval_queries (
    id          INTEGER PRIMARY KEY,
    text        TEXT NOT NULL UNIQUE,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    retired     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS eval_judgments (
    id        INTEGER PRIMARY KEY,
    query_id  INTEGER NOT NULL REFERENCES eval_queries(id),
    card_id   TEXT NOT NULL,
    grade     INTEGER NOT NULL CHECK (grade IN (0, 1, 2)),   -- 0 not, 1 partly, 2 relevant
    at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS eval_judgments_pair ON eval_judgments(query_id, card_id, id);
CREATE TRIGGER IF NOT EXISTS eval_judgments_no_update BEFORE UPDATE ON eval_judgments
BEGIN SELECT RAISE(ABORT, 'eval_judgments is append-only'); END;
CREATE TRIGGER IF NOT EXISTS eval_judgments_no_delete BEFORE DELETE ON eval_judgments
BEGIN SELECT RAISE(ABORT, 'eval_judgments is append-only'); END;

CREATE TABLE IF NOT EXISTS eval_runs (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    strategies  TEXT NOT NULL,            -- JSON list
    depth       INTEGER NOT NULL,
    input_seq   INTEGER,
    input_op    INTEGER,
    coverage    TEXT                      -- JSON {strategy: {"cards": n, "skipped": m}}
);

CREATE TABLE IF NOT EXISTS eval_results (
    run_id    INTEGER NOT NULL REFERENCES eval_runs(id),
    strategy  TEXT NOT NULL,              -- e.g. "qwen3-embedding-0.6b/T3" or "bm25/T3"
    query_id  INTEGER NOT NULL REFERENCES eval_queries(id),
    rank      INTEGER NOT NULL,           -- 1-based
    card_id   TEXT NOT NULL,
    score     REAL NOT NULL,
    PRIMARY KEY (run_id, strategy, query_id, rank)
);

-- ------------------------------------------------------------- sub-documents ---
-- A card's sub-documents per embedding profile and chunker (plugins/subdocs.py):
-- the head (board › list › title + labels) and structure-aware chunks of its
-- description, checklists, comments and text attachments, each with its exact
-- character span in the source. A cache: rebuilt for a card when card_hash
-- (its sources, context and the chunking parameters) changes. Embedded with
-- template "U:<chunker>"; embeddings.item_key = unit_key.
CREATE TABLE IF NOT EXISTS units (
    profile     TEXT NOT NULL,
    chunker     TEXT NOT NULL,
    unit_key    TEXT NOT NULL,              -- <kind>:<source_id>:<idx>
    card_id     TEXT NOT NULL,
    card_hash   TEXT NOT NULL,
    kind        TEXT NOT NULL,              -- head | description | checklist | comment | attachment
    source_id   TEXT NOT NULL,              -- card, checklist, comment action or attachment id
    idx         INTEGER NOT NULL,
    of_n        INTEGER NOT NULL,
    char_start  INTEGER NOT NULL,           -- span in the source text
    char_end    INTEGER NOT NULL,
    header      TEXT NOT NULL,              -- context line prepended to body chunks
    text        TEXT NOT NULL,              -- exactly what is embedded (before the model's prompt)
    tokens      INTEGER NOT NULL,           -- counted with the profile's own tokenizer
    created_at  TEXT NOT NULL,
    PRIMARY KEY (profile, chunker, unit_key)
);
CREATE INDEX IF NOT EXISTS units_card ON units(profile, chunker, card_id);

-- ---------------------------------------------------------- clustering sweeps ---
-- One recorded parameter sweep (plugins/sweep.py): every setting tried on the
-- same card vectors, with its measured shape, silhouette, list NMI and
-- stability. Append-only; the explorer shows the newest per profile/template/scope.
CREATE TABLE IF NOT EXISTS cluster_sweeps (
    id          INTEGER PRIMARY KEY,
    profile     TEXT NOT NULL,
    template    TEXT NOT NULL,
    scope       TEXT NOT NULL,              -- JSON list of board refs ([] = all open cards)
    cards       INTEGER NOT NULL,
    missing     INTEGER NOT NULL,
    lists       INTEGER NOT NULL,
    subsamples  INTEGER NOT NULL,
    rows        TEXT NOT NULL,              -- JSON list: setting + measurements
    seconds     REAL NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS cluster_sweeps_no_update BEFORE UPDATE ON cluster_sweeps
BEGIN SELECT RAISE(ABORT, 'cluster_sweeps is append-only'); END;
CREATE TRIGGER IF NOT EXISTS cluster_sweeps_no_delete BEFORE DELETE ON cluster_sweeps
BEGIN SELECT RAISE(ABORT, 'cluster_sweeps is append-only'); END;
