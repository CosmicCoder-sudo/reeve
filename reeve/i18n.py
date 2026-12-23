"""i18n: flat dotted-key catalogs with layered fallback (ru default).

Convention borrowed from a bigger engine's locale machinery, trimmed to
a single-user local agent: catalogs are flat JSON files (`{"estop.on":
"…", "approvals.asked": "…"}`), resolved through layers — a user
overlay (`~/.local/share/reeve/locales/<lang>.json`) wins over the
bundled catalog (`reeve/locales/<lang>.json`), and a missing key falls
through to the bare key itself (so inline Russian defaults keep
working while the catalog fills in). `t(key, **kwargs)` formats like
str.format. Catalogs load once per (lang, home) and are cached.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_BUNDLED_DIR = Path(__file__).resolve().parent / "locales"
_USER_DIRNAME = "locales"
_cache: dict[str, dict[str, str]] = {}
_current_lang = "ru"


def _user_dir() -> Path:
    from reeve.config import default_storage_path

    return default_storage_path().parent / _USER_DIRNAME


def _load_catalog(lang: str) -> dict[str, str]:
    key = f"{lang}:{_user_dir()}"
    if key in _cache:
        return _cache[key]
    merged: dict[str, str] = {}
    bundled = _BUNDLED_DIR / f"{lang}.json"
    try:
        merged.update(json.loads(bundled.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        pass  # no bundled catalog for this lang — keys fall through
    overlay = _user_dir() / f"{lang}.json"
    try:
        merged.update(json.loads(overlay.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        pass  # no user overlay — bundled entries stand
    _cache[key] = merged
    return merged


def set_language(lang: str) -> None:
    """Switch the active language (config `[ui] language`); the cache is
    keyed by lang, so switching back is free."""
    global _current_lang
    _current_lang = lang.strip() or "ru"


def current_language() -> str:
    return _current_lang


def t(key: str, **kwargs: Any) -> str:
    """Translate a dotted key with str.format kwargs; a missing key
    returns the key itself — inline Russian defaults keep working while
    catalogs fill in."""
    catalog = _load_catalog(_current_lang)
    template = catalog.get(key, key)
    if kwargs:
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError):
            return template
    return template


def reload() -> None:
    """Drop cached catalogs (the overlay may have changed on disk)."""
    _cache.clear()
