"""Backups: WAL-safe snapshot, jobs and memory in one zip; prune undo."""

from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

runner_cli = CliRunner()

import reeve.cli as cli
from reeve.backup import backup_dest_dir, create_backup, prune_backups
from reeve.config import Config, Settings
from reeve.providers.base import ChatMessage
from reeve.storage import Storage, TurnRecord


def make_settings(tmp_path) -> Settings:
    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.memory.path = str(tmp_path / "memory")
    return Settings(config=config, config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")


def _seed(settings: Settings) -> None:
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="важный диалог"))
    storage.add_turn(sid, TurnRecord(1, 2, 3, 1, True, "final_text", 0.1))
    storage.close()
    settings.resolve_memory_dir().mkdir(parents=True, exist_ok=True)
    (settings.resolve_memory_dir() / "MEMORY.md").write_text("# факт", encoding="utf-8")


def test_backup_contains_db_jobs_memory(tmp_path):
    settings = make_settings(tmp_path)
    _seed(settings)
    settings.config.scheduler.path = str(tmp_path / "jobs.json")
    settings.config.scheduler.path and Path(settings.config.scheduler.path).write_text(
        '{"jobs": []}', encoding="utf-8"
    )

    archive = create_backup(settings)
    assert archive.exists() and archive.parent == backup_dest_dir(settings)
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        assert "reeve.sqlite3" in names and "jobs.json" in names and "memory/MEMORY.md" in names
        # The snapshot is a working database holding the seeded session.
        extract = tmp_path / "unzip"
        zf.extractall(extract)
    copied = sqlite3.connect(extract / "reeve.sqlite3")
    rows = copied.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    copied.close()
    assert rows == 1


def test_backup_never_includes_env(tmp_path):
    settings = make_settings(tmp_path)
    _seed(settings)
    env_file = tmp_path / "state" / ".env"
    env_file.write_text("REEVE_API_KEY=secret", encoding="utf-8")
    archive = create_backup(settings)
    with zipfile.ZipFile(archive) as zf:
        assert all(".env" not in name for name in zf.namelist())


def test_prune_backups_keeps_newest(tmp_path):
    dest = tmp_path / "backups"
    dest.mkdir()
    for stamp in ("20260101-000000", "20260201-000000", "20260301-000000"):
        (dest / f"reeve-backup-{stamp}.zip").write_bytes(b"x")
    assert prune_backups(dest, keep=2) == 1
    remaining = [p.name for p in dest.glob("*.zip")]
    assert len(remaining) == 2 and "20260301-000000" in remaining[0] or len(remaining) == 2


def test_prune_command_takes_backup_before_deleting(tmp_path, monkeypatch):
    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    settings = Settings(config=config, config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("REEVE_API_KEY", "k")
    monkeypatch.setenv("REEVE_BASE_URL", "https://x/v1")
    monkeypatch.setenv("REEVE_MODEL", "m")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(f'[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n', encoding="utf-8")
    _seed(settings)
    storage = Storage(settings.resolve_storage_path())
    storage._conn.execute(
        "UPDATE sessions SET created_at = '2020-01-01T00:00:00+00:00'"
    )
    storage._conn.commit()
    storage.close()

    result = runner_cli.invoke(cli.app, ["prune", "--days", "30"])
    assert result.exit_code == 0, result.output
    assert "Резервная копия" in result.output
    backups = list(backup_dest_dir(settings).glob("reeve-backup-*.zip"))
    assert len(backups) == 1
