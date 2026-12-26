"""Load .env from the repo root, so `python -m ...` sees the same settings as `make`."""
from __future__ import annotations

import os
from pathlib import Path


def load_env(path: str | Path = Path(__file__).resolve().parent.parent / ".env") -> None:
    """Set KEY=VALUE lines as environment variables. Variables already set win."""
    path = Path(path)
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
