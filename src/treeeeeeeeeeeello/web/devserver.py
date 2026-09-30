"""Import target for `treeeeeeeeeeeello serve --reload` (uvicorn needs an import string).

Uses the default config (./workspaces.config.toml) and `.env`, or the
TREEEEEEEEEEEELLO_CONFIG / TREEEEEEEEEEEELLO_DATA_DIR environment variables.
"""

import os
from pathlib import Path

from ..config import load_config
from .app import create_app

_config = os.environ.get("TREEEEEEEEEEEELLO_CONFIG")
_data_dir = os.environ.get("TREEEEEEEEEEEELLO_DATA_DIR")
app = create_app(
    load_config(
        Path(_config) if _config else None, Path(_data_dir) if _data_dir else None
    ),
    read_only=bool(os.environ.get("TREEEEEEEEEEEELLO_READ_ONLY")),
)
