"""Skills curator: a deterministic lifecycle, zero tokens.

A skill nobody used for weeks is shelf-ware: it still occupies the index
line and the model's attention. The curator marks long-unused skills
stale and moves truly abandoned ones to `skills/.archive/` — a move,
never a deletion, always recoverable by `reeve skills restore`. Pinned
skills (`reeve skills pin`) bypass every transition; agent-created
skills get the same grace as any other; a skill observed for the first
time starts its clock now, so a fresh install never mutates on its
first tick.

Counters are floored: this runs unconfirmed, so a config typo (`0`,
negative) falls back to the default instead of archiving everything
overnight.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

USAGE_FILE = ".usage.json"
PINNED_FILE = ".pinned"
ARCHIVE_DIR = ".archive"
DEFAULT_STALE_DAYS = 14
DEFAULT_ARCHIVE_DAYS = 30


def _bounded_days(value: int, default: int) -> int:
    """Floor a configured interval at 1: a typo must not archive the
    whole library in one unconfirmed tick."""
    if not isinstance(value, int) or value <= 0:
        return default
    return value


def read_usage(folder: Path) -> dict:
    try:
        data = json.loads((folder / USAGE_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_usage(folder: Path, usage: dict) -> None:
    try:
        (folder / USAGE_FILE).write_text(
            json.dumps(usage, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except OSError:
        pass  # usage is telemetry, never load-bearing


def stamp_usage(folder: Path, *, used: bool = False, created_by: str | None = None) -> None:
    """Record `last_used` (a load) or `created_by` (an agent creation)."""
    usage = read_usage(folder)
    if used:
        usage["last_used"] = datetime.now().isoformat(timespec="seconds")
    if created_by and not usage.get("created_by"):
        usage["created_by"] = created_by
    if "last_used" not in usage:
        usage["last_used"] = usage.get("last_used") or datetime.now().isoformat(timespec="seconds")
    write_usage(folder, usage)


def is_pinned(folder: Path) -> bool:
    return (folder / PINNED_FILE).exists()


@dataclass
class CuratorReport:
    stale: list[str] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # pinned / fresh / exempt

    def summary(self) -> str:
        parts = []
        if self.stale:
            parts.append(f"помечены устаревшими: {', '.join(self.stale)}")
        if self.archived:
            parts.append(f"убраны в архив: {', '.join(self.archived)}")
        if self.skipped:
            parts.append(f"пропущены: {', '.join(self.skipped)}")
        return "; ".join(parts) or "изменений нет"


def curate_skills(
    root: Path,
    *,
    now: datetime,
    stale_days: int = DEFAULT_STALE_DAYS,
    archive_days: int = DEFAULT_ARCHIVE_DAYS,
) -> CuratorReport:
    """One deterministic pass over a skills root: mark, archive, skip."""
    stale_days = _bounded_days(stale_days, DEFAULT_STALE_DAYS)
    archive_days = _bounded_days(archive_days, DEFAULT_ARCHIVE_DAYS)
    report = CuratorReport()
    root = Path(root)
    if not root.is_dir():
        return report
    archive_root = root / ARCHIVE_DIR
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        usage = read_usage(folder)
        if is_pinned(folder):
            report.skipped.append(folder.name)
            continue
        if "last_used" not in usage:
            # First sight: seed the clock NOW — never judge an unobserved skill.
            usage["last_used"] = now.isoformat(timespec="seconds")
            write_usage(folder, usage)
            report.skipped.append(folder.name)
            continue
        try:
            last = datetime.fromisoformat(usage["last_used"])
        except (KeyError, ValueError):
            report.skipped.append(folder.name)
            continue
        idle_days = (now - last).days
        if idle_days >= archive_days:
            archive_root.mkdir(exist_ok=True)
            target = archive_root / folder.name
            if target.exists():  # a previous archive of the same name — keep both
                target = archive_root / f"{folder.name}-{now.strftime('%Y%m%d-%H%M')}"
            shutil.move(str(folder), str(target))
            report.archived.append(folder.name)
        elif idle_days >= stale_days:
            if not usage.get("stale"):
                usage["stale"] = True
                write_usage(folder, usage)
            report.stale.append(folder.name)
        else:
            if usage.get("stale"):
                usage.pop("stale", None)  # used again — back to active
                write_usage(folder, usage)
    return report


def restore_archived(root: Path, name: str) -> Path | None:
    """`reeve skills restore`: out of the archive, clock reset."""
    archive_root = Path(root) / ARCHIVE_DIR
    source = archive_root / name
    if not source.is_dir():
        return None
    target = Path(root) / name
    if target.exists():
        return None  # a live skill with the same name — the owner resolves it
    shutil.move(str(source), str(target))
    usage = read_usage(target)
    usage["last_used"] = datetime.now().isoformat(timespec="seconds")
    usage.pop("stale", None)
    write_usage(target, usage)
    return target
