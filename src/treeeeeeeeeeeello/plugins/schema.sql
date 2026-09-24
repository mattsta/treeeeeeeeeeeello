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
    completion_tokens  INTEGER
);
CREATE INDEX IF NOT EXISTS model_calls_run ON model_calls(run_id);

-- Which cards' content went into each call.
CREATE TABLE IF NOT EXISTS model_call_cards (
    call_id  INTEGER NOT NULL REFERENCES model_calls(id),
    card_id  TEXT NOT NULL,
    PRIMARY KEY (call_id, card_id)
);
CREATE INDEX IF NOT EXISTS model_call_cards_card ON model_call_cards(card_id);

CREATE TRIGGER IF NOT EXISTS model_calls_no_update BEFORE UPDATE ON model_calls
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
