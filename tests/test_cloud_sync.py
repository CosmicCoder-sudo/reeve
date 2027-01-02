"""Tests for the cloud sync engine: collectors, cursors, notes,
sync_once against a fake client. No network anywhere."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.cloud.credentials import CloudCredentials, SyncCursors, load_credentials, save_credentials
from reeve.cloud.sync import SyncEngine, sync_once
from reeve.config import Config
from reeve.providers.base import ChatMessage
from reeve.storage import Storage, ToolEventRecord, TurnRecord


@pytest.fixture
def storage(tmp_path):
    st = Storage(tmp_path / "reeve.sqlite3")
    yield st
    st.close()


class FakeCloudClient:
    """Records sync payloads, answers accepted counts. No HTTP."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def sync(self, payload: dict) -> dict:
        self.payloads.append(payload)
        return {"accepted": {name: len(rows) for name, rows in payload.items()}}


def seed_storage(storage: Storage) -> str:
    sid = storage.create_session(mode="oneshot", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="вопрос"))
    storage.add_message(sid, ChatMessage(role="assistant", content="ответ"))
    storage.add_tool_event(
        sid, ToolEventRecord(tool_name="read_file", arguments={"path": "a.txt"}, result="ок", status="executed")
    )
    storage.add_turn(sid, TurnRecord(10, 5, 15, 1, True, "final_text", 1.5))
    return sid


def test_rows_since_allowlist(tmp_path):
    st = Storage(tmp_path / "reeve.sqlite3")
    try:
        with pytest.raises(ValueError):
            st.rows_since("sqlite_master", 0)
    finally:
        st.close()


def test_collect_covers_all_sources_and_advances_cursors(tmp_path, storage):
    sid = seed_storage(storage)
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "MEMORY.md").write_text("# Память\nфакт", encoding="utf-8")
    (memory_dir / "USER.md").write_text("# Владелец\nДмитрий", encoding="utf-8")

    engine = SyncEngine(storage, memory_dir, FakeCloudClient())
    payload, cursors = engine.collect(SyncCursors())

    assert [s["localId"] for s in payload["sessions"]] == [sid]
    assert payload["sessions"][0]["mode"] == "oneshot"
    assert [m["role"] for m in payload["messages"]] == ["user", "assistant"]
    assert payload["toolEvents"][0]["toolName"] == "read_file"
    assert payload["toolEvents"][0]["arguments"] == {"path": "a.txt"}
    turn = payload["turns"][0]
    assert turn["totalTokens"] == 15 and turn["completed"] is True
    assert {n["kind"] for n in payload["notes"]} == {"memory", "user"}

    # Cursors landed on the last collected rowids.
    assert cursors.sessions > 0 and cursors.messages > 0
    assert cursors.tool_events > 0 and cursors.turns > 0
    assert set(cursors.notes) == {"memory", "user"}


def test_second_collect_is_empty_after_cursors(tmp_path, storage):
    seed_storage(storage)
    engine = SyncEngine(storage, tmp_path / "memory", FakeCloudClient())
    _, cursors = engine.collect(SyncCursors())
    payload, _ = engine.collect(cursors)
    assert payload == {}


def test_notes_resync_only_on_change(tmp_path, storage):
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "MEMORY.md").write_text("v1", encoding="utf-8")
    engine = SyncEngine(storage, memory_dir, FakeCloudClient())
    payload, cursors = engine.collect(SyncCursors())
    assert len(payload["notes"]) == 1

    # Same content — nothing to push.
    payload, _ = engine.collect(cursors)
    assert "notes" not in payload

    # Changed content — pushed again with the new hash.
    (memory_dir / "MEMORY.md").write_text("v2", encoding="utf-8")
    payload, _ = engine.collect(cursors)
    assert payload["notes"][0]["content"] == "v2"


def test_missing_memory_dir_is_not_fatal(tmp_path, storage):
    engine = SyncEngine(storage, tmp_path / "absent", FakeCloudClient())
    payload, cursors = engine.collect(SyncCursors())
    assert "notes" not in payload
    assert cursors.notes == {}


def test_run_pushes_and_returns_summary(tmp_path, storage):
    seed_storage(storage)
    client = FakeCloudClient()
    engine = SyncEngine(storage, tmp_path / "memory", client)
    result = engine.run(SyncCursors())
    assert result["skipped"] is False
    assert result["accepted"] == {"sessions": 1, "messages": 2, "toolEvents": 1, "turns": 1}
    assert len(client.payloads) == 1


class _StubSettings:
    def __init__(self, storage_path: Path, memory_dir: Path) -> None:
        self._storage_path = storage_path
        self._memory_dir = memory_dir

    def resolve_storage_path(self) -> Path:
        return self._storage_path

    def resolve_memory_dir(self) -> Path:
        return self._memory_dir


def test_sync_once_persists_cursors_and_last_sync(tmp_path):
    storage_path = tmp_path / "reeve.sqlite3"
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "MEMORY.md").write_text("факт", encoding="utf-8")

    st = Storage(storage_path)
    sid = st.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    st.add_message(sid, ChatMessage(role="user", content="вопрос"))
    st.close()

    client = FakeCloudClient()
    creds = CloudCredentials(api_url="https://cloud.test", device_token="tok")
    result = sync_once(_StubSettings(storage_path, memory_dir), creds, client=client)

    assert result["skipped"] is False
    assert creds.last_sync_at is not None
    assert creds.cursors.messages > 0
    assert "memory" in creds.cursors.notes

    # Nothing new — the next run skips the network entirely.
    result = sync_once(_StubSettings(storage_path, memory_dir), creds, client=client)
    assert result["skipped"] is True
    assert len(client.payloads) == 1


def test_sync_once_requires_link(tmp_path):
    with pytest.raises(Exception):
        sync_once(_StubSettings(tmp_path / "db.sqlite", tmp_path), CloudCredentials())


def test_credentials_roundtrip_and_permissions(tmp_path):
    storage_path = tmp_path / "reeve.sqlite3"
    creds = CloudCredentials(
        api_url="https://cloud.test",
        device_token="rvd_secret",
        device_id="dev-1",
        device_name="workstation",
        account_email="owner@example.com",
        cursors=SyncCursors(sessions=3, messages=7, notes={"memory": "abc"}),
    )
    save_credentials(storage_path, creds)
    loaded = load_credentials(storage_path)
    assert loaded == creds

    file_path = storage_path.parent / "cloud.json"
    mode = oct(file_path.stat().st_mode & 0o777)
    assert mode == "0o600"


def test_corrupt_credentials_file_reads_as_unlinked(tmp_path):
    storage_path = tmp_path / "reeve.sqlite3"
    path = storage_path.parent / "cloud.json"
    path.write_text("{not json", encoding="utf-8")
    creds = load_credentials(storage_path)
    assert creds.linked is False


def test_cloud_config_defaults():
    config = Config()
    assert config.cloud.url == ""
    assert config.cloud.auto_sync is False
    assert config.cloud.sync_interval_minutes == 15
