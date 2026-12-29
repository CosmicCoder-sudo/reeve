"""Staged memory writes: the store, the tool behavior in unattended modes,
and the build_loop wiring."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.pending import PendingError, PendingStore  # noqa: E402
from reeve.tools.memory import build_memory_tools  # noqa: E402


def make_store(tmp_path) -> PendingStore:
    return PendingStore(tmp_path / "memory", base=tmp_path / "pending" / "memory")


# ------------------------------------------------------------------ store

def test_stage_roundtrip_and_diff(tmp_path):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "MEMORY.md").write_text("старый факт\n", encoding="utf-8")
    store = make_store(tmp_path)
    write = store.stage("memory", "новый факт\n", mode="scheduled", session_id="s1")
    assert write.file == "MEMORY.md"
    assert "-старый факт" in write.diff
    assert "+новый факт" in write.diff
    assert [w.id for w in store.list()] == [write.id]
    loaded = store.get(write.id)
    assert loaded is not None
    assert loaded.mode == "scheduled"
    assert loaded.session_id == "s1"


def test_stage_new_file_has_empty_diff(tmp_path):
    store = make_store(tmp_path)
    write = store.stage("user", "предпочтения владельца", mode="oneshot")
    assert write.file == "USER.md"
    assert write.diff == ""


def test_approve_applies_content_and_discards(tmp_path):
    store = make_store(tmp_path)
    write = store.stage("memory", "# Память\n- факт", mode="scheduled")
    approved = store.approve(write.id)
    assert approved.id == write.id
    memory_file = tmp_path / "memory" / "MEMORY.md"
    assert memory_file.read_text(encoding="utf-8") == "# Память\n- факт"
    assert store.list() == []


def test_approve_snapshots_the_previous_file(tmp_path):
    """A ✓ on the wrong card must stay recoverable: the overwritten file
    goes to .bak first; a first write has nothing to snapshot and applies."""
    store = make_store(tmp_path)
    first = store.stage("memory", "версия один", mode="oneshot")
    store.approve(first.id)
    second = store.stage("memory", "версия два", mode="oneshot")
    store.approve(second.id)
    memory_file = tmp_path / "memory" / "MEMORY.md"
    backup = tmp_path / "memory" / "MEMORY.md.bak"
    assert memory_file.read_text(encoding="utf-8") == "версия два"
    assert backup.read_text(encoding="utf-8") == "версия один"


def test_deny_discards_without_touching_memory(tmp_path):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "USER.md").write_text("как было", encoding="utf-8")
    store = make_store(tmp_path)
    write = store.stage("user", "как хочет агент", mode="oneshot")
    store.deny(write.id)
    assert (memory / "USER.md").read_text(encoding="utf-8") == "как было"
    assert store.list() == []


def test_unknown_id_and_foreign_file_rejected(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(PendingError, match="не найдена"):
        store.approve("nope")
    write = store.stage("memory", "x", mode="oneshot")
    # A record whose file points outside the memory dir must not be applied.
    record = json.loads((store.dir / f"{write.id}.json").read_text(encoding="utf-8"))
    record["file"] = "../../escaped.md"
    (store.dir / f"{write.id}.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(PendingError, match="посторонний файл"):
        store.approve(write.id)


def test_broken_record_treated_as_absent(tmp_path):
    store = make_store(tmp_path)
    (store.dir / "broken.json").write_text("{не json", encoding="utf-8")
    assert store.list() == []


# ------------------------------------------------------------------- tool

def test_memory_write_stages_in_unattended(tmp_path):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "MEMORY.md").write_text("старое\n", encoding="utf-8")
    store = PendingStore(memory, base=tmp_path / "pending")
    _, write_tool = build_memory_tools(memory, pending=store, mode="scheduled")
    # Free of the guard: nothing to confirm — the write is staged, not applied.
    assert write_tool.approval({"file": "memory", "content": "новое"}, tmp_path) is None
    answer = write_tool.run({"file": "memory", "content": "новое"}, tmp_path)
    assert "отложена" in answer
    assert (memory / "MEMORY.md").read_text(encoding="utf-8") == "старое\n"
    assert len(store.list()) == 1


def test_memory_write_gated_without_pending(tmp_path):
    _, write_tool = build_memory_tools(tmp_path / "memory")
    need = write_tool.approval({"file": "user", "content": "x"}, tmp_path)
    assert need is not None
    assert "USER.md" in need.description


# ----------------------------------------------------------------- wiring

def make_settings(tmp_path) -> Settings:
    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.memory.path = str(tmp_path / "memory")
    return Settings(
        config=config, config_path=None, env_path=None,
        api_key="k", base_url="https://x/v1", model="m",
    )


def test_build_loop_wires_staging_only_in_unattended(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    settings = make_settings(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir()

    scheduled = runtime.build_loop(settings, Mode.SCHEDULED, workdir=workdir)
    write_tool = scheduled._registry.get("memory_write")
    assert write_tool.approval({"file": "memory", "content": "x"}, workdir) is None

    interactive = runtime.build_loop(
        settings, Mode.INTERACTIVE, confirm=lambda q: True, workdir=workdir
    )
    write_tool = interactive._registry.get("memory_write")
    assert write_tool.approval({"file": "memory", "content": "x"}, workdir) is not None

    # The staged dir sits next to the configured storage, not in the user's home.
    assert (tmp_path / "state" / "pending" / "memory").is_dir()
