"""Machine state: non-secret values that are not config.toml material.

`reeve model` writes the model override here instead of rewriting
config.toml — the stdlib reads TOML (`tomllib`) but has no writer, and a
hand-rolled TOML rewriter risks mangling a file the owner maintains.
The file lives next to the SQLite database, follows the same atomic
temp-file + rename pattern as JobStore, and holds no secrets: precedence
is REEVE_MODEL (env/.env) > state.json > nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def default_state_path() -> Path:
    """`state.json` next to the SQLite database."""
    from reeve.config import default_storage_path

    return default_storage_path().parent / "state.json"


class StateStore:
    """One small JSON document; loads lazily, saves atomically."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path).expanduser() if path else default_state_path()
        self._path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def path(self) -> Path:
        return self._path

    def model_override(self) -> str:
        """The stored model name ("" when unset or the file is broken)."""
        data = self._read()
        return str(data.get("model", "")).strip()

    def set_model(self, model: str) -> None:
        self._write({**self._read(), "model": model.strip()})

    def reset_model(self) -> None:
        self._write({**self._read(), "model": ""})

    # ------------------------------------------------------------ internals

    def _read(self) -> dict:
        if not self._path.is_file():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)  # atomic on POSIX and Windows
