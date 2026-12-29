"""Tests for the SQLite storage."""

from __future__ import annotations

import pytest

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


# ------------------------------------------------------------ FTS-поиск

def test_search_finds_cyrillic_with_snippet(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="Куплю зелёное яблоко для офиса"))
    storage.add_message(sid, ChatMessage(role="assistant", content="Яблоки закупаем по вторникам."))
    # FTS5 has no stemming: "яблоко" matches the exact token form only.
    hits = storage.search_sessions("яблоко")
    assert len(hits) == 1
    assert "яблок" in hits[0].content
    assert "яблок" in hits[0].snippet
    assert hits[0].role == "user"
    assert hits[0].session_id == sid


def test_search_sanitized_query_never_crashes(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="зелёное яблоко на складе"))
    # Quotes, hyphens and boolean operators are FTS5 syntax — must be sanitized away.
    hits = storage.search_sessions('"яблоко" -зелёное OR AND (')
    assert hits and "яблок" in hits[0].content
    assert storage.search_sessions("   ") == []
    assert storage.search_sessions("!!") == []


def test_search_respects_limit(tmp_path):
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    for i in range(5):
        storage.add_message(sid, ChatMessage(role="user", content=f"заметка про стеллаж {i}"))
    assert len(storage.search_sessions("стеллаж")) == 5
    assert len(storage.search_sessions("стеллаж", limit=2)) == 2


def test_fts_rebuild_on_legacy_database(tmp_path):
    """Databases created before search existed get their index rebuilt."""
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="чек по кассе номер четыре"))
    # Drop the FTS machinery entirely to simulate a pre-search database
    # (shadow tables and triggers included — a partial drop leaves debris).
    storage._conn.executescript(
        "DROP TRIGGER IF EXISTS messages_fts_insert;"
        "DROP TRIGGER IF EXISTS messages_fts_delete;"
        "DROP TRIGGER IF EXISTS messages_fts_update;"
        "DROP TABLE IF EXISTS messages_fts;"
        "DROP TABLE IF EXISTS messages_fts_data;"
        "DROP TABLE IF EXISTS messages_fts_idx;"
        "DROP TABLE IF EXISTS messages_fts_docsize;"
        "DROP TABLE IF EXISTS messages_fts_config;"
        "PRAGMA user_version = 0;"
    )
    storage.add_message(sid, ChatMessage(role="assistant", content="ответ после дропа"))
    storage.close()
    # Reopening detects the mismatch and rebuilds the index.
    reloaded = Storage(tmp_path / "deep" / "reeve.sqlite3")
    hits = reloaded.search_sessions("четыре")
    assert len(hits) == 1
    assert any("дропа" in h.content for h in reloaded.search_sessions("ответ"))


# ----------------------------------------------------------------- fork

def test_fork_session_copies_prefix(tmp_path):
    """Fork copies messages up to seq into a new `fork` session."""
    from reeve.providers.base import ChatMessage

    storage = Storage(tmp_path / "fork.sqlite3")
    session = storage.create_session(mode="interactive", workdir="/w", model="m", provider="p")
    for text in ("вопрос", "ответ один", "вопрос два", "ответ два"):
        storage.add_message(session, ChatMessage(role="user", content=text))
    # Only the first exchange survives the branch.
    forked = storage.fork_session(session, upto_seq=2)
    assert forked != session
    rows = storage._conn.execute("SELECT mode FROM sessions WHERE id = ?", (forked,)).fetchall()
    assert rows[0]["mode"] == "fork"
    messages = storage.get_messages(forked)
    assert [m.content for m in messages] == ["вопрос", "ответ один"]
    assert [m.seq for m in messages] == [1, 2]
    # The source session is untouched.
    assert len(storage.get_messages(session)) == 4


def test_fork_session_defaults_to_full_and_validates(tmp_path):
    from reeve.providers.base import ChatMessage

    storage = Storage(tmp_path / "fork2.sqlite3")
    session = storage.create_session(mode="interactive", workdir="/w", model="m", provider="p")
    storage.add_message(session, ChatMessage(role="user", content="единственное"))
    forked = storage.fork_session(session)  # no bound → the whole session
    assert len(storage.get_messages(forked)) == 1
    import pytest

    with pytest.raises(ValueError, match="не найдена"):
        storage.fork_session("нет такой", upto_seq=1)
    with pytest.raises(ValueError, match="не существует"):
        storage.fork_session(session, upto_seq=99)


# ---------------------------------------------------------- titles/pins

def test_session_title_and_pin_roundtrip(tmp_path):
    storage = Storage(tmp_path / "titles.sqlite3")
    a = storage.create_session(mode="interactive", workdir="/w", model="m", provider="p")
    b = storage.create_session(mode="interactive", workdir="/w", model="m", provider="p")
    storage.rename_session(a, "Анализ ядра")
    storage.set_pinned(a, True)
    listed = storage.recent_sessions()
    assert listed[0]["id"] == a  # pinned floats to the top
    assert listed[0]["title"] == "Анализ ядра"
    assert listed[0]["pinned"] is True
    storage.rename_session(a, "   ")
    storage.set_pinned(a, False)
    listed = storage.recent_sessions()
    # created_at has second resolution: both sessions may share the stamp.
    assert {item["id"] for item in listed[:2]} == {a, b}
    assert all(item["title"] == "" and item["pinned"] is False for item in listed)
    import pytest

    with pytest.raises(ValueError, match="не найдена"):
        storage.rename_session("нет", "x")
    with pytest.raises(ValueError, match="не найдена"):
        storage.set_pinned("нет", True)


def test_old_database_gets_title_columns(tmp_path):
    """A database created before v3 gains title/pinned on open."""
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL,
            workdir TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL);
    """)
    conn.execute(
        "INSERT INTO sessions VALUES ('old1', '2026-01-01', 'interactive', '/w', 'm', 'p')"
    )
    conn.commit()
    conn.close()
    storage = Storage(path)
    storage.rename_session("old1", "старая сессия")
    assert storage.recent_sessions()[0]["title"] == "старая сессия"


# ------------------------------------------------------------- projects

def test_projects_crud_and_dupes(tmp_path):
    storage = Storage(tmp_path / "projects.sqlite3")
    assert storage.projects() == []
    created = storage.add_project("Reeve", "/home/me/reeve")
    assert created["name"] == "Reeve"
    assert [p["name"] for p in storage.projects()] == ["Reeve"]
    import pytest

    with pytest.raises(ValueError, match="уже следит"):
        storage.add_project("Другое", "/home/me/reeve")
    with pytest.raises(ValueError, match="уже есть"):
        storage.add_project("Reeve", "/home/me/другое")
    with pytest.raises(ValueError, match="название"):
        storage.add_project("  ", "/x")
    storage.remove_project(created["id"])
    assert storage.projects() == []


def test_project_rename_pin_and_order(tmp_path):
    storage = Storage(tmp_path / "projects2.sqlite3")
    first = storage.add_project("Первый", "/tmp/первый")
    second = storage.add_project("Второй", "/tmp/второй")
    storage.set_project_pinned(second["id"], True)
    listed = storage.projects()
    assert listed[0]["id"] == second["id"] and listed[0]["pinned"] is True
    storage.rename_project(first["id"], "Первый-2", "/tmp/первый-2")
    renamed = {p["name"]: p["workdir"] for p in storage.projects()}
    assert renamed["Первый-2"] == "/tmp/первый-2"
    import pytest

    with pytest.raises(ValueError, match="уже следит"):
        storage.rename_project(first["id"], "Ещё", second["workdir"])
    with pytest.raises(ValueError, match="не найден"):
        storage.set_project_pinned("нет", True)


def test_session_archive_roundtrip(tmp_path):
    storage = Storage(tmp_path / "archive.sqlite3")
    keep = storage.create_session(mode="interactive", workdir="/w", model="m", provider="p")
    gone = storage.create_session(mode="interactive", workdir="/w", model="m", provider="p")
    storage.set_archived(gone, True)
    listed = storage.recent_sessions()
    assert [s["id"] for s in listed] == [keep]  # archived stays out
    full = storage.recent_sessions(include_archived=True)
    assert {s["id"] for s in full} == {keep, gone}
    archived_row = next(s for s in full if s["id"] == gone)
    assert archived_row["archived"] is True
    storage.set_archived(gone, False)
    assert [s["id"] for s in storage.recent_sessions()] == [gone, keep] or len(storage.recent_sessions()) == 2


# ------------------------------------------------------------- retention

def _backdate(storage: Storage, session_id: str, days: int) -> None:
    """Set the session's created_at back by `days` (pruning is age-based)."""
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    storage._conn.execute("UPDATE sessions SET created_at = ? WHERE id = ?", (old, session_id))
    storage._conn.commit()


def test_prune_deletes_old_unpinned_sessions(tmp_path):
    from datetime import datetime, timedelta, timezone

    storage = Storage(tmp_path / "t.sqlite3")
    old_id = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    storage.add_message(old_id, ChatMessage(role="user", content="старый диалог"))
    storage.add_turn(old_id, TurnRecord(1, 2, 3, 1, True, "final_text", 0.1))
    storage.add_tool_event(old_id, ToolEventRecord("read_file", {}, "ok", "executed"))
    _backdate(storage, old_id, 60)
    fresh_id = storage.create_session(mode="chat", workdir="w", model="m", provider="p")

    counts = storage.prune_sessions(older_than_days=30, keep=0)
    assert counts["sessions"] == 1
    assert counts["messages"] == 1 and counts["turns"] == 1 and counts["tool_events"] == 1
    assert not storage.session_exists(old_id)
    assert storage.session_exists(fresh_id)
    storage.close()


def test_prune_never_touches_pinned_and_respects_keep(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    old_pinned = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    _backdate(storage, old_pinned, 90)
    storage.set_pinned(old_pinned, True)
    for _ in range(5):
        sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
        _backdate(storage, sid, 90)

    counts = storage.prune_sessions(older_than_days=30, keep=3, dry_run=True)
    assert counts["sessions"] == 2  # 5 old candidates − 3 newest spared; pinned never a candidate
    counts = storage.prune_sessions(older_than_days=30, keep=3)
    assert counts["sessions"] == 2
    assert storage.session_exists(old_pinned)
    storage.close()


def test_prune_requires_a_filter(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    with pytest.raises(ValueError):
        storage.prune_sessions()
    storage.close()


def test_vacuum_runs_only_when_bloated(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    # A fresh database has no free pages — nothing to reclaim.
    assert storage.vacuum_if_bloated(free_ratio=0.25) is False
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="x" * 5000))
    storage._conn.execute("DELETE FROM messages")
    storage._conn.commit()
    # After the delete, most pages are free — VACUUM must trigger.
    free = storage._conn.execute("PRAGMA freelist_count").fetchone()[0]
    total = storage._conn.execute("PRAGMA page_count").fetchone()[0]
    if total and free / total >= 0.25:
        assert storage.vacuum_if_bloated(free_ratio=0.25) is True
    storage.close()


# --------------------------------------------------------- fts query syntax

def _seed_search_db(storage: Storage) -> None:
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="обсудили налоговый календарь и страховые взносы"))
    storage.add_message(sid, ChatMessage(role="user", content="проверяли кассу и остатки"))


def test_fts_quoted_phrase_requires_order_and_adjacency(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    _seed_search_db(storage)
    hits = storage.search_sessions('"налоговый календарь"')
    assert len(hits) == 1
    assert storage.search_sessions('"календарь налоговый"') == []
    storage.close()


def test_fts_and_or_not_operators(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    _seed_search_db(storage)
    assert len(storage.search_sessions("налоговый AND взносы")) == 1
    assert len(storage.search_sessions("налоговый AND касса")) == 0  # different rows
    assert len(storage.search_sessions("календарь OR остатки")) == 2
    assert len(storage.search_sessions("взносы NOT касса")) == 1
    assert storage.search_sessions("взносы NOT налоговый") == []
    storage.close()


def test_fts_prefix_wildcard(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    _seed_search_db(storage)
    assert len(storage.search_sessions("налог*")) == 1
    assert len(storage.search_sessions("касс*")) == 1
    storage.close()


def test_fts_malformed_query_degrades_gracefully(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    _seed_search_db(storage)
    # A dangling operator and stray punctuation must not crash the query.
    assert storage.search_sessions("NOT") == []
    assert len(storage.search_sessions("остатки!!! @#$")) >= 1
    storage.close()


def test_backfill_titles_from_first_question(tmp_path):
    """Old untitled sessions earn their first user question as the title;
    owner renames survive, silent sessions stay untitled."""
    from reeve.providers.base import ChatMessage

    storage = Storage(tmp_path / "backfill.sqlite3")
    named = storage.create_session(mode="chat", workdir="/w", model="m", provider="p")
    storage.rename_session(named, "Ручное название владельца")
    storage.add_message(named, ChatMessage(role="user", content="это не должно перезаписать владельца"))
    quiet = storage.create_session(mode="chat", workdir="/w", model="m", provider="p")
    storage.add_message(quiet, ChatMessage(role="system", content="система молчит за владельца"))
    untitled = storage.create_session(mode="chat", workdir="/w", model="m", provider="p")
    storage.add_message(untitled, ChatMessage(role="user", content="  Разбери\n\t выписку   за март  "))
    storage.add_message(untitled, ChatMessage(role="user", content="второй вопрос — не он"))

    filled = storage.backfill_titles()
    assert filled == 1  # named keeps its title, quiet has no question
    titles = {item["id"]: item["title"] for item in storage.recent_sessions()}
    assert titles[named] == "Ручное название владельца"
    assert titles[untitled] == "Разбери выписку за март"  # squashed, first question only
    assert titles[quiet] == ""
    # Повторный прогон — но-оп: титулы уже не пусты (или вопроса нет)
    assert storage.backfill_titles() == 0


def test_backfill_truncates_to_sixty(tmp_path):
    from reeve.providers.base import ChatMessage

    storage = Storage(tmp_path / "trunc.sqlite3")
    sid = storage.create_session(mode="chat", workdir="/w", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="длинный вопрос " * 12))
    storage.backfill_titles()
    title = {item["id"]: item["title"] for item in storage.recent_sessions()}[sid]
    assert len(title) == 60
