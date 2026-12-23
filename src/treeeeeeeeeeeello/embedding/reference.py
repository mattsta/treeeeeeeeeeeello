"""Run the reference implementation (sentence-transformers) in an isolated,
pinned environment and return its vectors and the model's published config.

The app runs on free-threaded Python, where sentence-transformers' Rust
tokenizer can't be installed; the reference therefore runs under its own
interpreter via `uv run --isolated`, with pinned versions so results are
reproducible. It is used to *verify* runtimes and read each model's own
prompts, never in the serving path.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from importlib import resources
from typing import Any

REFERENCE_PYTHON = "3.13"
REFERENCE_PACKAGES = (
    "sentence-transformers==6.3.0",
    "transformers==5.27.1",
    "torch==2.16.0",
    "einops==0.8.2",  # nomic-embed-text's remote code imports it
)


class ReferenceError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReferenceResult:
    model: str
    prompts: dict[str, str]
    default_prompt_name: str | None
    max_seq_length: int
    similarity_fn_name: str | None
    dims: int
    vectors: list[list[float]]
    versions: dict[str, str]


def encode(
    model: str,
    texts: list[str],
    prompt_name: str | None = None,
    prompt: str | None = None,
    trust_remote_code: bool = False,
    timeout_s: float = 1800,
) -> ReferenceResult:
    worker = resources.files(__package__).joinpath("reference_worker.py")
    command = ["uv", "run", "--isolated", "--no-project", "--python", REFERENCE_PYTHON]
    for package in REFERENCE_PACKAGES:
        command += ["--with", package]
    command += ["python", str(worker)]
    request = {
        "model": model,
        "texts": texts,
        "prompt_name": prompt_name,
        "prompt": prompt,
        "trust_remote_code": trust_remote_code,
    }
    done = subprocess.run(
        command,
        input=json.dumps(request),
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout_s,
    )
    if done.returncode != 0:
        raise ReferenceError(
            f"reference worker failed ({done.returncode}):\n{done.stderr[-2000:]}"
        )
    data: dict[str, Any] = json.loads(done.stdout)
    return ReferenceResult(**data)
