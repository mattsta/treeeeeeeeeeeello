# Configuration

- [Where settings come from](#where-settings-come-from)
- [Credentials: `.env`](#credentials-env)
- [`[settings]`](#settings)
- [`[workspaces.<name>]`](#workspacesname)
- [`[schedule]`](#schedule)
- [`[server]`](#server)
- [`[embedding]`](#embedding)
- [`[models]`](#models)
- [`[interchange]`](#interchange)
- [Environment variables](#environment-variables)

## Where settings come from

| File                             | Holds                                    | In git |
| -------------------------------- | ---------------------------------------- | ------ |
| `workspaces.config.example.toml` | a commented starting point               | yes    |
| `workspaces.config.toml`         | your configuration                       | no     |
| `workspaces.config.local.toml`   | optional; layered on top, table by table | no     |
| `.env`                           | credentials                              | no     |

The local file suits settings that differ between machines sharing one configuration,
such as model paths. Unknown keys in `[models]`, `[models.server]`, `[server]`,
`[schedule]`, `[interchange]` and embedding profiles are refused, so a typo is noticed.
Relative paths are relative to the configuration file.

Another configuration, store or credentials file for one command:

```sh
uv run treeeeeeeeeeeello --config other.toml --data-dir data/sandbox --env-file other.env status
```

These come before the command. To experiment safely, copy the store and work on that:

```sh
uv run treeeeeeeeeeeello backup data/sandbox
uv run treeeeeeeeeeeello --data-dir data/sandbox serve --port 8500
```

## Credentials: `.env`

```
API_KEY=<key from your Power-Up admin page>
TRELLO_TOKEN=<token from `auth-url`, starts with ATTA>
```

Environment variables of the same names win over the file. Credentials are sent only to
Trello, in a header, and never written to logs or the store.

## `[settings]`

| Key                    | Default  | Meaning                                                                                 |
| ---------------------- | -------- | --------------------------------------------------------------------------------------- |
| `data_dir`             | `"data"` | where the store, attachments, backups and logs live                                     |
| `other_boards`         | `true`   | also mirror boards in none of your workspaces: personal ones, those you were invited to |
| `download_attachments` | `true`   | store uploaded files; the default for every workspace                                   |

## `[workspaces.<name>]`

One section per workspace. `<name>` is what you call it in commands
(`fetch-all --workspace <name>`).

| Key                     | Default           | Meaning                                                    |
| ----------------------- | ----------------- | ---------------------------------------------------------- |
| `organization`          | required          | the workspace's short name or id, as `workspaces` lists it |
| `include_closed_boards` | `true`            | mirror closed boards too (they are counted separately)     |
| `boards`                | all               | only these boards, by id, shortLink or name                |
| `download_attachments`  | from `[settings]` | store uploaded files                                       |

```toml
[workspaces.family]
organization = "our-family-workspace"

[workspaces.work]
organization = "acme-inc"
boards = ["Product Roadmap", "Hiring"]
download_attachments = false
```

## `[schedule]`

What the web server does by itself while it runs. Without this section, nothing.

| Key                  | Default | Meaning                                                      |
| -------------------- | ------- | ------------------------------------------------------------ |
| `sync_every_hours`   | off     | sync everything this long after the last good sync           |
| `backup_every_hours` | off     | back up the store and attachments this often                 |
| `backup_keep`        | all     | how many scheduled backups to keep; others are never removed |

```toml
[schedule]
sync_every_hours = 6
backup_every_hours = 24
backup_keep = 7
```

## `[server]`

Tuning for the web server. The defaults carry 200 people on one board.

| Key               | Default | Meaning                                                           |
| ----------------- | ------- | ----------------------------------------------------------------- |
| `threads`         | 64      | requests handled at the same time                                 |
| `live_tick_ms`    | 100     | cursors and presence are sent this often                          |
| `lease_ttl_s`     | 15      | a field being edited is released this long after its last renewal |
| `slow_request_ms` | 500     | requests slower than this are logged                              |

## `[embedding]`

Models for search by meaning and for topics ([MODELS](MODELS.md#local-embeddings)).
`default` names the profile used where only one is needed. The example configuration
has three tested profiles; you only need the files of those you use.

`[embedding.profiles.<name>]`:

| Key           | Meaning                                                                         |
| ------------- | ------------------------------------------------------------------------------- |
| `gguf`        | the model file (required)                                                       |
| `reference`   | the model's Hugging Face repository, to check against (required)                |
| `port`        | where its server listens (required; one per profile)                            |
| `context`     | how many tokens fit (required); longer texts are split, never cut               |
| `pooling`     | only if the model's card asks for one                                           |
| `prompts`     | texts put before a `query`, a `document` or a `clustering` input, from its card |
| `server_args` | further `llama-server` flags                                                    |

After changing a profile, run `embed audit <name>`.

## `[models]`

The chat model for `llm.categorize` ([MODELS](MODELS.md#categorizing-with-a-chat-model)).
Any server that speaks the OpenAI API works.

| Key            | Default  | Meaning                                                            |
| -------------- | -------- | ------------------------------------------------------------------ |
| `base_url`     | required | where a running server is, e.g. `http://127.0.0.1:8080/v1`         |
| `chat_model`   |          | the model's name, as that server lists it                          |
| `api_key_file` |          | a file holding the key, if the server wants one                    |
| `api_key_env`  |          | or the name of a variable holding it, in `.env` or the environment |
| `timeout_s`    | 120      | give up on a request after this long                               |
| `allow_remote` | `false`  | permit a server on another machine; card text is sent to it        |

`[models.server]`, optional: the `llama-server` to start when nothing answers there.

| Key                 | Default                  | Meaning                                           |
| ------------------- | ------------------------ | ------------------------------------------------- |
| `gguf`              | required                 | the model file; for a split model, its first part |
| `port`              | 8094                     | where it listens                                  |
| `context`           | 16384                    | tokens                                            |
| `binary`            | `llama-server` on `PATH` | another build of it                               |
| `server_args`       | none                     | further flags                                     |
| `memory_reserve_gb` | 10% of memory            | don't start unless this much would stay free      |

`chat status` says whether it is attached, would start, or would be refused, and why.

## `[interchange]`

| Key        | Meaning                                                                                                    |
| ---------- | ---------------------------------------------------------------------------------------------------------- |
| `adapters` | directories holding your own adapters ([INTERCHANGE](INTERCHANGE.md)), as `interchange new-adapter` prints |

## Environment variables

| Variable                       | Effect                                                                                                          |
| ------------------------------ | --------------------------------------------------------------------------------------------------------------- |
| `API_KEY`, `TRELLO_TOKEN`      | credentials; they win over `.env`                                                                               |
| `VISUAL`, `EDITOR`             | the editor `synth edit` opens                                                                                   |
| `TREEEEEEEEEEEELLO_STATE_DIR`  | where running processes are registered (default: `~/.local/state/treeeeeeeeeeeello`, or under `XDG_STATE_HOME`) |
| `TREEEEEEEEEEEELLO_PROC_OWNER` | the owner recorded for processes started from here, for `procs stop --owner`                                    |
| `SQLITE_TMPDIR`                | where `storage vacuum` writes its temporary copy                                                                |

`TREEEEEEEEEEEELLO_CONFIG`, `TREEEEEEEEEEEELLO_DATA_DIR` and
`TREEEEEEEEEEEELLO_READ_ONLY` are set by `serve --reload` for its own child process. Use
the options above instead.
