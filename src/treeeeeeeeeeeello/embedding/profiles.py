"""Embedding model profiles: how each model must be run and prompted.

A profile is declared in workspaces.config.toml under [embedding.profiles.<name>].
Prompts are copied from the model's own published sentence-transformers config
(`treeeeeeeeeeeello models reference <repo>` prints it) and `embed audit`
re-checks them against it, so nothing about a model's usage is guessed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import ConfigError, ModelConfig

PURPOSES = ("query", "document", "clustering")


@dataclass(frozen=True)
class EmbeddingProfile:
    name: str
    gguf: Path
    reference: str  # Hugging Face repo of the reference implementation
    port: int
    context: int  # tokens; inputs must fit (llama.cpp errors, never truncates)
    pooling: str | None = None  # None = the GGUF's own default
    prompts: dict[str, str] = field(default_factory=dict)  # purpose -> prefix
    server_args: tuple[
        str, ...
    ] = ()  # extra llama-server flags (e.g. workarounds), recorded in the log
    data_dir: Path | None = None  # where the server writes its log (set from config)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def prompt(self, purpose: str) -> str:
        if purpose not in PURPOSES:
            raise ValueError(f"unknown purpose {purpose!r}; use one of {PURPOSES}")
        return self.prompts.get(purpose, self.prompts.get("document", ""))

    def model_config(self) -> ModelConfig:
        """A ModelConfig for ModelClient, so every call is recorded in model_calls."""
        return ModelConfig(
            base_url=self.base_url, embed_model=self.name, timeout_s=300.0
        )


def parse(
    section: dict[str, Any], base: Path, data_dir: Path | None = None
) -> tuple[str | None, dict[str, EmbeddingProfile]]:
    profiles = {}
    for name, p in section.get("profiles", {}).items():
        missing = {"gguf", "reference", "port", "context"} - set(p)
        if missing:
            raise ConfigError(f"[embedding.profiles.{name}] missing {sorted(missing)}")
        unknown = set(p) - {
            "gguf",
            "reference",
            "port",
            "context",
            "pooling",
            "prompts",
            "server_args",
        }
        if unknown:
            raise ConfigError(
                f"[embedding.profiles.{name}] unknown keys {sorted(unknown)}"
            )
        profiles[name] = EmbeddingProfile(
            name=name,
            gguf=(base / p["gguf"]).resolve(),
            reference=p["reference"],
            port=int(p["port"]),
            context=int(p["context"]),
            pooling=p.get("pooling"),
            prompts=dict(p.get("prompts", {})),
            server_args=tuple(str(a) for a in p.get("server_args", [])),
            data_dir=data_dir,
        )
    default = section.get("default")
    if default and default not in profiles:
        raise ConfigError(f"[embedding] default {default!r} is not a profile")
    return default, profiles


def from_config(config: Any) -> tuple[str | None, dict[str, EmbeddingProfile]]:
    """Profiles from an AppConfig; paths are relative to the config file."""
    base = config.path.parent if config.path else Path.cwd()
    return parse(config.embedding or {}, base, config.data_dir)


def default_profile(config: Any) -> EmbeddingProfile | None:
    """The configured default profile (or the only one), else None."""
    default, profiles = from_config(config)
    if default:
        return profiles[default]
    return next(iter(profiles.values())) if len(profiles) == 1 else None
