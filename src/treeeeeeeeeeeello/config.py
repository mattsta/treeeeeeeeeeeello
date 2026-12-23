"""Configuration: credentials from the environment / `.env`, workspaces from TOML."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path("workspaces.config.toml")
OTHER_BOARDS = "other-boards"  # the pass for boards outside every workspace
DEFAULT_DATA_DIR = Path("data")
DB_FILENAME = "treeeeeeeeeeeello.sqlite3"

KEY_VAR = "API_KEY"
TOKEN_VAR = "TRELLO_TOKEN"
"""Checked in order; the first one set is used as the Trello user token.
API_SECRET is last: a Power-Up secret is not a token, but some setups store one there."""
TOKEN_VARS = (TOKEN_VAR, "API_TOKEN", "API_SECRET")


class ConfigError(Exception):
    pass


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a `KEY=value` file. Blank lines and `#` comments are ignored."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        values[key] = value.strip().strip('"').strip("'")
    return values


@dataclass(frozen=True)
class Credentials:
    key: str
    token: str
    token_source: str = TOKEN_VAR

    def redacted(self) -> str:
        return f"key=…{self.key[-4:]} token=…{self.token[-4:]} (token from {self.token_source})"


def load_env(env_file: Path = Path(".env"), *names: str) -> dict[str, str]:
    """The `.env` file, with real environment variables winning for the Trello
    credentials and any further `names`."""
    names = (KEY_VAR, *TOKEN_VARS, *names)
    merged = read_env_file(env_file)
    merged.update({k: v for k, v in os.environ.items() if k in names})
    return merged


NO_KEY = (
    f"{KEY_VAR} is not set. Get a key from your Power-Up admin page "
    "(https://trello.com/power-ups/admin) and add it to {} as "
    f"{KEY_VAR}=... (see README, Setup)"
)


def load_api_key(env_file: Path = Path(".env")) -> str:
    key = load_env(env_file).get(KEY_VAR)
    if not key:
        raise ConfigError(NO_KEY.format(env_file))
    return key


def load_credentials(env_file: Path = Path(".env")) -> Credentials:
    env = load_env(env_file)
    key = env.get(KEY_VAR)
    if not key:
        raise ConfigError(NO_KEY.format(env_file))
    for var in TOKEN_VARS:
        if env.get(var):
            return Credentials(key=key, token=env[var], token_source=var)
    raise ConfigError(
        f"no token found (checked {', '.join(TOKEN_VARS)}). Run `treeeeeeeeeeeello auth-url`, "
        f"approve access, and add the token to {env_file} as {TOKEN_VAR}=..."
    )


@dataclass(frozen=True)
class WorkspaceConfig:
    name: str
    """Trello organization id or short name (the `name` in trello.com/w/<name>)."""
    organization: str
    include_closed_boards: bool = True
    """Empty means every board in the workspace; otherwise board ids or names."""
    boards: tuple[str, ...] = ()
    download_attachments: bool = True
    """Not a workspace: every board the token can see that is in none of its
    workspaces (personal boards, boards you were invited to)."""
    outside: bool = False


@dataclass(frozen=True)
class ChatServerConfig:
    """[models.server]: the llama-server to start when nothing answers at base_url."""

    gguf: Path  # the model file; for a split model, its first shard
    port: int = 8094
    context: int = 16384
    binary: Path | None = None  # default: llama-server on PATH
    server_args: tuple[str, ...] = ()
    memory_reserve_gb: float | None = None  # keep this much free (default: 10%)


@dataclass(frozen=True)
class ModelConfig:
    """An OpenAI-compatible endpoint (Ollama, llama.cpp, vLLM, LM Studio, or a
    hosted API). Everything sent to it is recorded in `model_calls`. An endpoint on
    another machine is refused unless `allow_remote` is set."""

    base_url: str
    chat_model: str | None = None
    embed_model: str | None = None
    """Name of an environment / .env variable holding the API key, if any."""
    api_key_env: str | None = None
    api_key_file: Path | None = None  # or a file holding the key
    timeout_s: float = 120.0
    allow_remote: bool = False
    server: ChatServerConfig | None = None


@dataclass(frozen=True)
class ScheduleConfig:
    """[schedule]: what the web server does by itself. Unset means never."""

    sync_every_hours: float | None = None
    backup_every_hours: float | None = None
    backup_keep: int | None = None  # scheduled backups to keep (unset: all)


# [server] tuning (measured with `treeeeeeeeeeeello loadtest`; see docs/LIVE.md).
SERVER_DEFAULTS: dict[str, float] = {
    "threads": 64,  # worker threads for sync routes
    "live_tick_ms": 100,  # cursors and presence batched per room this often
    "lease_ttl_s": 15,  # an editing lease lives this long after its last renewal
    "slow_request_ms": 500,  # requests slower than this are logged
}


@dataclass(frozen=True)
class AppConfig:
    path: Path | None
    data_dir: Path
    workspaces: dict[str, WorkspaceConfig] = field(default_factory=dict)
    models: ModelConfig | None = None
    """Raw [embedding] section; parsed by treeeeeeeeeeeello.embedding.profiles.from_config."""
    embedding: dict = field(default_factory=dict)
    """[server] tuning: threads, live_tick_ms, lease_ttl_s, slow_request_ms (defaults in SERVER_DEFAULTS)."""
    server: dict = field(default_factory=dict)
    """[interchange]: `adapters` = directories with your own TIX adapters (*.py), relative to the config."""
    adapter_dirs: tuple[Path, ...] = ()
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)

    def server_setting(self, key: str) -> float:
        return self.server.get(key, SERVER_DEFAULTS[key])

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_FILENAME

    @property
    def attachments_dir(self) -> Path:
        return self.data_dir / "attachments"

    def workspace(self, name: str) -> WorkspaceConfig:
        try:
            return self.workspaces[name]
        except KeyError:
            known = ", ".join(sorted(self.workspaces)) or "(none configured)"
            raise ConfigError(
                f"unknown workspace {name!r}; configured: {known}"
            ) from None


def _models(m: dict, base: Path) -> ModelConfig:
    def path(value: str) -> Path:
        return (base / Path(value).expanduser()).resolve()

    def known(section: str, given: dict, keys: set[str]) -> None:
        if unknown := set(given) - keys:
            raise ConfigError(f"[{section}] unknown keys {sorted(unknown)}")

    m = dict(m)
    known("models", m, set(ModelConfig.__dataclass_fields__))
    if not m.get("base_url"):
        raise ConfigError(
            "[models] needs base_url (an OpenAI-compatible API, e.g. http://localhost:11434/v1)"
        )
    if m.get("api_key_file"):
        m["api_key_file"] = path(m["api_key_file"])
    if (s := m.get("server")) is not None:
        known("models.server", s, set(ChatServerConfig.__dataclass_fields__))
        if not s.get("gguf"):
            raise ConfigError("[models.server] needs gguf (the model file)")
        s: dict[str, Any] = {**s, "gguf": path(s["gguf"])}
        if s.get("binary"):
            s["binary"] = path(s["binary"])
        s["server_args"] = tuple(str(a) for a in s.get("server_args", ()))
        m["server"] = ChatServerConfig(**s)
    return ModelConfig(**m)


def _schedule(given: dict) -> ScheduleConfig:
    known = set(ScheduleConfig.__dataclass_fields__)
    if unknown := set(given) - known:
        raise ConfigError(
            f"[schedule] unknown keys {sorted(unknown)}; known: {sorted(known)}"
        )
    for key, value in given.items():
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if key == "backup_keep":
            if not number or not isinstance(value, int) or value < 1:
                raise ConfigError(
                    f"[schedule] backup_keep must be a whole number of at least 1, not {value!r}"
                )
        elif not number or not math.isfinite(value) or value <= 0:
            raise ConfigError(
                f"[schedule] {key} must be a positive number of hours, not {value!r}"
            )
    return ScheduleConfig(**given)


def _layer(doc: dict, over: dict) -> dict:
    """`over` on top of `doc`, table by table."""
    return {
        **doc,
        **{
            k: _layer(doc[k], v)
            if isinstance(v, dict) and isinstance(doc.get(k), dict)
            else v
            for k, v in over.items()
        },
    }


def load_config(path: Path | None = None, data_dir: Path | None = None) -> AppConfig:
    """Load the TOML config. A missing default config is fine (query-only use)."""
    config_path = path or DEFAULT_CONFIG_PATH
    if not config_path.exists():
        if path is not None:
            raise ConfigError(f"config file not found: {config_path}")
        return AppConfig(path=None, data_dir=data_dir or DEFAULT_DATA_DIR)

    doc = tomllib.loads(config_path.read_text())
    local = config_path.with_suffix(".local.toml")  # this machine only, gitignored
    if local.exists():
        doc = _layer(doc, tomllib.loads(local.read_text()))
    settings = doc.get("settings", {})
    base = config_path.parent
    resolved_data_dir = data_dir or base / settings.get(
        "data_dir", str(DEFAULT_DATA_DIR)
    )

    workspaces = {}
    for name, ws in doc.get("workspaces", {}).items():
        if "organization" not in ws:
            raise ConfigError(
                f"workspace {name!r} needs an `organization` (id or short name)"
            )
        workspaces[name] = WorkspaceConfig(
            name=name,
            organization=ws["organization"],
            include_closed_boards=ws.get("include_closed_boards", True),
            boards=tuple(ws.get("boards", ())),
            download_attachments=ws.get(
                "download_attachments", settings.get("download_attachments", True)
            ),
        )
    if workspaces and settings.get("other_boards", True):
        workspaces.setdefault(
            OTHER_BOARDS,
            WorkspaceConfig(
                name=OTHER_BOARDS,
                organization="in none of your workspaces",
                download_attachments=settings.get("download_attachments", True),
                outside=True,
            ),
        )
    models = None
    if (m := doc.get("models")) is not None:
        models = _models(m, base)
    server = doc.get("server", {})
    interchange = doc.get("interchange", {})
    if unknown := set(interchange) - {"adapters"}:
        raise ConfigError(
            f"[interchange] unknown keys {sorted(unknown)}; known: ['adapters']"
        )
    adapter_dirs = tuple((base / d).resolve() for d in interchange.get("adapters", []))
    if unknown := set(server) - set(SERVER_DEFAULTS):
        raise ConfigError(
            f"[server] unknown keys {sorted(unknown)}; known: {sorted(SERVER_DEFAULTS)}"
        )
    for key, value in server.items():
        if not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(
                f"[server] {key} must be a positive number, not {value!r}"
            )
    return AppConfig(
        path=config_path,
        data_dir=resolved_data_dir,
        workspaces=workspaces,
        models=models,
        embedding=doc.get("embedding", {}),
        server=server,
        adapter_dirs=adapter_dirs,
        schedule=_schedule(doc.get("schedule", {})),
    )
