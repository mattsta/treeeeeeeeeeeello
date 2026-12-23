"""Reference embedding worker (runs in an isolated environment).

Invoked only via `treeeeeeeeeeeello.embedding.reference`, which starts it with
`uv run --isolated --python <pinned> --with sentence-transformers==<pinned>`.
It must not import anything from this package: the app's environment (free-
threaded Python) can't install sentence-transformers, so this file is run
standalone. Protocol: one JSON request on stdin, one JSON response on stdout.

request:  {"model": "<hf repo>", "texts": [...], "prompt_name": "query"|null,
           "prompt": "<literal prefix>"|null, "trust_remote_code": bool}
response: {"model": ..., "prompts": {...}, "max_seq_length": int,
           "similarity_fn_name": str|null, "dims": int, "vectors": [[...]],
           "versions": {...}}
"""

import json
import sys


def main() -> None:
    request = json.load(sys.stdin)
    import sentence_transformers
    import torch
    import transformers
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(
        request["model"],
        trust_remote_code=request.get("trust_remote_code", False),
        device="cpu",
    )
    # One text at a time: a batch pads every text to the longest, so a single long card
    # made 24 texts take over 30 minutes on the CPU.
    kwargs = {
        "normalize_embeddings": True,
        "convert_to_numpy": True,
        "batch_size": 1,
    }
    if request.get("prompt_name"):
        kwargs["prompt_name"] = request["prompt_name"]
    elif request.get("prompt") is not None:
        kwargs["prompt"] = request["prompt"]
    vectors = model.encode(request["texts"], **kwargs) if request["texts"] else []
    json.dump(
        {
            "model": request["model"],
            "prompts": dict(getattr(model, "prompts", {}) or {}),
            "default_prompt_name": getattr(model, "default_prompt_name", None),
            "max_seq_length": model.max_seq_length,
            "similarity_fn_name": getattr(model, "similarity_fn_name", None),
            "dims": model.get_sentence_embedding_dimension(),
            "vectors": [[float(x) for x in v] for v in vectors],
            "versions": {
                "sentence_transformers": sentence_transformers.__version__,
                "transformers": transformers.__version__,
                "torch": torch.__version__,
            },
        },
        sys.stdout,
    )


if __name__ == "__main__":
    main()
