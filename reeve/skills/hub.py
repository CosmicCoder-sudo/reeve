"""Skills Hub: named taps (skill sources) + search + install by name.

A tap is a git repository whose subfolders hold skills (SKILL.md each).
The owner registers taps once; `reeve skills search` scans them for a
query and `reeve skills install <tap>/<skill>` installs with full
provenance (source, revision, checksum — the batch-14 origin.json).
Dangerous content is refused at install regardless of the tap's trust
level; the trust level only decides whether a `caution` verdict needs
an extra --force confirm.

The registry lives next to jobs.json — one file, atomic writes.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

TAPS_FILE = "skills-taps.json"


@dataclass
class Tap:
    name: str  # kebab-case id
    url: str  # git URL (https or local path)
    trust: str = "community"  # community | trusted
    added_at: str = ""


class HubError(ValueError):
    """Invalid hub operation (bad tap name, duplicate, missing)."""


class TapRegistry:
    """Named skill sources; JSON, atomic save."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data.get("taps", []) if isinstance(data, dict) else []
        except (OSError, ValueError):
            return []

    def _save(self, taps: list[dict[str, Any]]) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"taps": taps}, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        tmp.replace(self._path)

    def list(self) -> list[Tap]:
        return [Tap(**row) for row in self._load()]

    def get(self, name: str) -> Tap | None:
        for row in self._load():
            if row["name"] == name:
                return Tap(**row)
        return None

    def add(self, *, name: str, url: str, trust: str = "community") -> Tap:
        from datetime import datetime, timezone

        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}$", name):
            raise HubError("Имя тапа: строчная латиница, цифры, «-» и «_» (до 64 знаков).")
        if trust not in ("community", "trusted"):
            raise HubError("Уровень доверия: community или trusted.")
        taps = self._load()
        if any(row["name"] == name for row in taps):
            raise HubError(f"Тап «{name}» уже зарегистрирован.")
        tap = Tap(
            name=name,
            url=url,
            trust=trust,
            added_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        taps.append(asdict(tap))
        self._save(taps)
        return tap

    def remove(self, name: str) -> bool:
        taps = self._load()
        kept = [row for row in taps if row["name"] != name]
        if len(kept) == len(taps):
            return False
        self._save(kept)
        return True


_TAP_SKILL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


def tap_skills(tap: Tap, *, cache_root: Path) -> list[dict[str, str]]:
    """Clone the tap shallowly into the cache and index its skills:
    [{name, dir, description}]. The clone is cached per (url, revision)
    so repeated searches don't re-download."""
    import subprocess

    cache = Path(cache_root) / "hub" / re.sub(r"[^a-z0-9_-]", "_", tap.name.lower())
    marker = cache / ".cloned"
    if not marker.exists():
        if cache.exists():
            shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(
                ["git", "clone", "--depth", "1", tap.url, str(cache)],
                check=True, capture_output=True, timeout=120,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise HubError(f"Тап «{tap.name}» не клонируется: {exc.__class__.__name__}") from exc
        marker.write_text("1", encoding="utf-8")

    from reeve.skills.loader import parse_front_matter

    skills: list[dict[str, str]] = []
    for folder in sorted(cache.iterdir()):
        skill_md = folder / "SKILL.md"
        if not folder.is_dir() or folder.name.startswith(".") or not skill_md.is_file():
            continue
        try:
            raw = skill_md.read_text(encoding="utf-8")
            meta, _body = parse_front_matter(raw)
            name = str(meta.get("name") or folder.name).strip()
            description = re.sub(r"\s+", " ", str(meta.get("description") or ""))[:160]
            skills.append({"name": name, "dir": str(folder), "description": description})
        except (OSError, UnicodeDecodeError):
            continue
    return skills


import shutil  # noqa: E402  (used by tap_skills)


def search_taps(taps: list[Tap], query: str, *, cache_root: Path) -> list[dict[str, Any]]:
    """Case-insensitive substring match over skill names and descriptions,
    per tap; returns [{tap, name, description, dir}]."""
    query_l = query.strip().lower()
    hits: list[dict[str, Any]] = []
    failed: list[str] = []
    for tap in taps:
        try:
            skills = tap_skills(tap, cache_root=cache_root)
        except HubError:
            failed.append(tap.name)
            continue  # an unreachable tap must not kill the whole search
        for skill in skills:
            hay = (skill["name"] + " " + skill["description"]).lower()
            if query_l in hay:
                hits.append({"tap": tap.name, **skill})
    if failed:
        hits.append({"tap": failed[0], "name": "", "dir": "",
                     "description": f"тап недоступен: {', '.join(failed)}"})
    return hits
