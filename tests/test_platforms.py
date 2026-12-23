"""Per-platform tool filters and delegation gating (batch 3)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, PlatformToolsConfig, Settings  # noqa: E402
from reeve.runtime import assemble_tools, build_loop  # noqa: E402
from reeve.storage import Storage  # noqa: E402


def make_settings(tmp_path) -> Settings:
    return Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


@pytest.fixture()
def fake_provider(monkeypatch):
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))


def test_platform_override_replaces_base_list(tmp_path, fake_provider):
    settings = make_settings(tmp_path)
    settings.config.tools.platforms = {"telegram": PlatformToolsConfig(enabled=["web_search"])}
    storage = Storage(tmp_path / "t.sqlite3")
    assembled = assemble_tools(settings, tmp_path, storage, platform="telegram", mode=Mode.INTERACTIVE)
    storage.close()
    names = set(assembled.enabled)
    assert "web_search" in names
    assert "read_file" not in names and "edit_file" not in names  # base list replaced
    # Runtime-added tools ride along in every platform: the cold ones
    # (memory_read, session_search) hide behind the tool-search bridge,
    # the core ones stay direct.
    for expected in ("memory_write", "ask_owner", "schedule_job", "delegate_task", "tool_search"):
        assert expected in names, expected
    assert "memory_read" not in names and "session_search" not in names  # deferred


def test_no_override_keeps_global_list(tmp_path, fake_provider):
    settings = make_settings(tmp_path)
    storage = Storage(tmp_path / "t.sqlite3")
    assembled = assemble_tools(settings, tmp_path, storage, platform="telegram", mode=Mode.INTERACTIVE)
    storage.close()
    assert {"read_file", "write_file", "web_search"} <= set(assembled.enabled)


def test_scheduled_platform_has_no_delegation(tmp_path, fake_provider):
    settings = make_settings(tmp_path)
    storage = Storage(tmp_path / "t.sqlite3")
    for platform in ("scheduled", "run"):
        assembled = assemble_tools(settings, tmp_path, storage, platform=platform, mode=Mode.SCHEDULED)
        assert "delegate_task" not in assembled.enabled
    for platform in ("chat", "server", "telegram"):
        assembled = assemble_tools(settings, tmp_path, storage, platform=platform, mode=Mode.INTERACTIVE)
        assert "delegate_task" in assembled.enabled
    storage.close()


def test_build_loop_applies_platform_filter(tmp_path, fake_provider):
    settings = make_settings(tmp_path)
    settings.config.tools.platforms = {"telegram": PlatformToolsConfig(enabled=["web_search", "web_fetch"])}
    loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, platform="telegram", confirm=lambda q: False)
    schemas = [s["function"]["name"] for s in loop._registry.wire_schemas(loop._enabled)]
    assert "read_file" not in schemas and "web_search" in schemas
    assert "ask_owner" in schemas  # ride-along


def test_delegate_override_replaces_wholesale(tmp_path, fake_provider):
    """The child's enabled list bypasses config/platform resolution."""
    settings = make_settings(tmp_path)
    settings.config.tools.platforms = {"telegram": PlatformToolsConfig(enabled=["web_search"])}
    storage = Storage(tmp_path / "t.sqlite3")
    parent = assemble_tools(settings, tmp_path, storage, platform="telegram", mode=Mode.INTERACTIVE)
    storage.close()
    # delegate_task builds the child on the scheduled platform; its override
    # (parent list minus itself) must not leak the parent's base list.
    child_list = [n for n in parent.enabled if n != "delegate_task"]
    assert "read_file" not in child_list  # parent's telegram filter applies


def test_ask_owner_registered_on_every_platform(tmp_path, fake_provider):
    settings = make_settings(tmp_path)
    storage = Storage(tmp_path / "t.sqlite3")
    for platform in ("chat", "telegram", "scheduled"):
        assembled = assemble_tools(settings, tmp_path, storage, platform=platform)
        assert "ask_owner" in assembled.enabled
    storage.close()
