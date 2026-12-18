"""Tests for the SQLite storage."""

from __future__ import annotations

from reeve.providers.base import ChatMessage, ToolCallData, Usage
from reeve.storage import Storage, ToolEventRecord, TurnRecord, usage_to_dict


def make_storage(tmp_path) -> Storage:
    return Storage(tmp_path / "deep" / "reeve.sqlite3")  # папка создаётся сама


def test_session_and_messages_roundtrip(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="oneshot", workdir=str(tmp_path), model="m", provider="p")
    assert storage.session_exists(sid)
    storage.add_message(sid, ChatMessage(role="user", content="вопрос"))
    storage.add_message(
        sid,
        ChatMessage(
            role="assistant",
            content=None,
            tool_calls=[ToolCallData(id="c1", name="read_file", arguments={"path": "a.txt"})],
        ),
    )
    storage.add_message(sid, ChatMessage(role="tool", content="текст файла", tool_call_id="c1"))
    messages = storage.get_messages(sid)
    assert [m.role for m in messages] == ["user", "assistant", "tool"]
    assert messages[1].tool_calls[0].name == "read_file"
    assert messages[2].tool_call_id == "c1"
    storage.close()


def test_tool_events_recorded(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_tool_event(
        sid,
        ToolEventRecord(tool_name="write_file", arguments={"path": "x"}, result="Записано", status="executed"),
    )
    storage.add_tool_event(
        sid,
        ToolEventRecord(tool_name="write_file", arguments={"path": "/etc"}, result="ЗАПРЕЩЕНО", status="denied"),
    )
    events = storage.get_tool_events(sid)
    assert [e.status for e in events] == ["executed", "denied"]
    assert events[1].arguments == {"path": "/etc"}
    storage.close()


def test_turns_and_usage_totals(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="oneshot", workdir="/tmp", model="m", provider="p")
    storage.add_turn(sid, TurnRecord(10, 5, 15, 1, True, "final_text", 1.5))
    storage.add_turn(sid, TurnRecord(20, 10, 30, 2, False, "iterations_limit", 2.0))
    totals = storage.session_usage(sid)
    assert totals == {"input_tokens": 30, "output_tokens": 15, "total_tokens": 45, "api_calls": 3}
    storage.close()


def test_usage_to_dict_fields(tmp_path):
    usage = Usage(input_tokens=1, output_tokens=2, total_tokens=3)
    data = usage_to_dict(usage)
    assert set(data) >= {"input_tokens", "output_tokens", "total_tokens"}
    assert data["cache_read_tokens"] is None


def test_messages_seq_and_utc_timestamps(tmp_path):
    import re

    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    id1 = storage.add_message(sid, ChatMessage(role="user", content="первый"))
    id2 = storage.add_message(sid, ChatMessage(role="user", content="второй"))
    assert id2 == id1 + 1
    row = storage._conn.execute(
        "SELECT created_at FROM messages WHERE id = ?", (id1,)
    ).fetchone()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", row["created_at"])


def test_tool_calls_roundtrip_exact(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    call = ToolCallData(id="c9", name="read_file", arguments={"path": "a.txt", "limit": 2})
    storage.add_message(sid, ChatMessage(role="assistant", content=None, tool_calls=[call]))
    back = storage.get_messages(sid)[0].tool_calls[0]
    assert back == call
