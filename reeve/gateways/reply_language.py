"""The owner's reply-language preference, persisted next to the database.

Shared by the gateways: `reeve email`, the Telegram bot and the desktop
all read the same state.json key, so the agent answers in one language
regardless of the surface. `None` = the default rules (Russian soul).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

STATE_KEY = "reply_language"


def _state_path(settings: Any) -> Path:
    return Path(settings.resolve_storage_path()).parent / "state.json"


def load_reply_language(settings: Any) -> str | None:
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get(STATE_KEY)
    return str(value).strip().lower() or None if value else None


def save_reply_language(settings: Any, lang: str | None) -> None:
    path = _state_path(settings)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    if lang:
        data[STATE_KEY] = lang.strip().lower()
    else:
        data.pop(STATE_KEY, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
