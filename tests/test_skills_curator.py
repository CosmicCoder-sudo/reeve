"""Skills curator: deterministic lifecycle — mark stale, archive as a move."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from reeve.skills.curator import (
    curate_skills,
    is_pinned,
    read_usage,
    restore_archived,
    stamp_usage,
)
from reeve.skills.loader import load_skills


def make_skill(root: Path, name: str, body: str = "Процедура из шагов.") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Тест\n---\n\n{body}\n", encoding="utf-8"
    )
    return folder


def test_first_sight_seeds_and_skips(tmp_path):
    root = tmp_path / "skills"
    make_skill(root, "fresh")
    now = datetime(2026, 12, 23, 12, 0)
    report = curate_skills(root, now=now)
    assert report.skipped == ["fresh"] and not report.stale and not report.archived
    assert "last_used" in read_usage(root / "fresh")  # the clock started NOW


def test_stale_then_archive_transitions(tmp_path):
    root = tmp_path / "skills"
    folder = make_skill(root, "old")
    now = datetime(2026, 12, 23, 12, 0)
    # 20 days idle → stale but present.
    stamp_usage(folder, used=True)
    usage = read_usage(folder)
    usage["last_used"] = (now - timedelta(days=20)).isoformat(timespec="seconds")
    (folder / ".usage.json").write_text(__import__("json").dumps(usage), encoding="utf-8")
    report = curate_skills(root, now=now)
    assert report.stale == ["old"] and not report.archived
    assert folder.exists()
    # At 40 days it moves to the archive (never deleted).
    usage["last_used"] = (now - timedelta(days=40)).isoformat(timespec="seconds")
    (folder / ".usage.json").write_text(__import__("json").dumps(usage), encoding="utf-8")
    report = curate_skills(root, now=now)
    assert report.archived == ["old"]
    assert not folder.exists()
    assert (root / ".archive" / "old" / "SKILL.md").exists()  # recoverable


def test_pinned_bypasses_everything(tmp_path):
    root = tmp_path / "skills"
    folder = make_skill(root, "pinned-skill")
    (folder / ".pinned").write_text("", encoding="utf-8")
    now = datetime(2026, 12, 23, 12, 0)
    report = curate_skills(root, now=now)
    assert report.skipped == ["pinned-skill"]
    assert folder.exists()


def test_recent_use_revives(tmp_path):
    root = tmp_path / "skills"
    folder = make_skill(root, "revived")
    now = datetime(2026, 12, 23, 12, 0)
    stamp_usage(folder, used=True)
    usage = read_usage(folder)
    usage["stale"] = True
    usage["last_used"] = (now - timedelta(days=2)).isoformat(timespec="seconds")
    (folder / ".usage.json").write_text(__import__("json").dumps(usage), encoding="utf-8")
    report = curate_skills(root, now=now)
    assert report.stale == []  # used again — back to active
    assert read_usage(folder).get("stale") is None


def test_restore_resets_clock(tmp_path):
    root = tmp_path / "skills"
    folder = make_skill(root, "gone")
    now = datetime(2026, 12, 23, 12, 0)
    curate_skills(root, now=now, stale_days=1, archive_days=1)  # instant archive (floored to 1 day)
    # Hmm: first-sight seeding means 0 idle days — archive needs an old stamp.
    if folder.exists():  # seeded fresh → not archived; force the state instead
        usage = read_usage(folder)
        usage["last_used"] = (now - timedelta(days=50)).isoformat(timespec="seconds")
        (folder / ".usage.json").write_text(__import__("json").dumps(usage), encoding="utf-8")
        curate_skills(root, now=now, stale_days=1, archive_days=1)
    assert not folder.exists()
    restored = restore_archived(root, "gone")
    assert restored is not None and restored.exists()
    assert read_usage(restored).get("stale") is None
    assert restore_archived(root, "gone") is None  # already out of the archive


def test_loader_sees_stale_and_ignores_archive(tmp_path):
    root = tmp_path / "skills"
    live = make_skill(root, "live")
    usage = read_usage(live)
    usage["stale"] = True
    (live / ".usage.json").write_text(__import__("json").dumps(usage), encoding="utf-8")
    archive = root / ".archive" / "buried"
    archive.mkdir(parents=True)
    (archive / "SKILL.md").write_text("---\nname: buried\ndescription: x\n---\n\nтекст\n", encoding="utf-8")
    index = load_skills([root])
    assert index.names() == ["live"]  # the archive is invisible to the index
    assert index.get("live").stale is True


def test_config_days_are_floored(tmp_path):
    root = tmp_path / "skills"
    folder = make_skill(root, "x")
    now = datetime(2026, 12, 23, 12, 0)
    stamp_usage(folder, used=True)
    usage = read_usage(folder)
    usage["last_used"] = (now - timedelta(days=3)).isoformat(timespec="seconds")
    (folder / ".usage.json").write_text(__import__("json").dumps(usage), encoding="utf-8")
    # A typo'd 0 for archive_days falls back to the 30-day default: 3 idle
    # days must NOT archive anything.
    report = curate_skills(root, now=now, stale_days=0, archive_days=0)
    assert report.archived == [] and folder.exists()
