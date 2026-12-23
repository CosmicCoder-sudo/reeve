"""Z2 telemetry: per-call duration/bytes/class in tool_events; v4 migration."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.storage import Storage
from reeve.tools.registry import action_class  # noqa: E402


def test_action_classes_cover_the_registry():
    from reeve.tools import build_registry
    from reeve.tools.registry import DESTRUCTIVE_TOOLS, READ_ONLY_TOOLS

    registry = build_registry()
    for tool_name in registry.names():
        cls = action_class(tool_name)
        if tool_name in READ_ONLY_TOOLS:
            assert cls == "read_only", tool_name
        elif tool_name in DESTRUCTIVE_TOOLS:
            assert cls == "destructive", tool_name
        else:
            assert cls == "side_effect", tool_name


def test_turn_records_telemetry_per_tool_call(tmp_path):
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.tools import build_registry

    provider = FakeProvider([
        assistant_tool("read_file", {"path": "заметка.txt"}),
        assistant_text("прочитал"),
    ])
    (tmp_path / "заметка.txt").write_text("данные", encoding="utf-8")
    registry = build_registry()
    storage = Storage(tmp_path / "s.sqlite3")
    loop = AgentLoop(
        provider=provider, registry=registry,
        gate=__import__("reeve.approval", fromlist=["ApprovalGate"]).ApprovalGate(
            __import__("reeve.approval", fromlist=["Mode"]).Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    result = loop.run("что в файле?")
    events = storage.get_tool_events(result.session_id)
    assert len(events) == 1
    event = events[0]
    assert event.duration_ms is not None and event.duration_ms >= 0
    assert event.output_bytes is not None and event.output_bytes > 0
    assert event.action_class == "read_only"
    storage.close()


def test_v4_migration_adds_telemetry_columns(tmp_path):
    """An old v3 database (no telemetry columns) migrates on open."""
    import sqlite3

    db_path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at TEXT, mode TEXT, workdir TEXT,
                               model TEXT, provider TEXT, title TEXT DEFAULT '', pinned INTEGER DEFAULT 0,
                               archived INTEGER DEFAULT 0);
        CREATE TABLE tool_events (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, tool_name TEXT,
                                  arguments TEXT, result TEXT, status TEXT, created_at TEXT);
        INSERT INTO sessions (id, created_at, mode, workdir, model, provider) VALUES ('s1', 'x', 'chat', 'w', 'm', 'p');
        INSERT INTO tool_events (session_id, tool_name, arguments, result, status, created_at)
        VALUES ('s1', 'read_file', '{}', 'ok', 'executed', 'x');
        PRAGMA user_version = 3;
    """)
    conn.commit()
    conn.close()

    from reeve.storage import Storage

    storage = Storage(db_path)
    columns = {row[1] for row in storage._conn.execute("PRAGMA table_info(tool_events)")}
    assert {"duration_ms", "output_bytes", "action_class"} <= columns
    # The migration chain keeps stamping forward (v6 = the images column).
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == 6
    events = storage.get_tool_events("s1")
    assert events[0].duration_ms is None  # old rows stay, telemetry is NULL
    storage.close()
