"""Cross-session recall tools: search and read over real Storage."""

from __future__ import annotations

import pytest

from reeve.providers.base import ChatMessage
from reeve.storage import Storage
from reeve.tools.sessions import build_session_tools


@pytest.fixture()
def storage(tmp_path) -> Storage:
    db = Storage(tmp_path / "recall.sqlite3")
    sid_a = db.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    db.add_message(sid_a, ChatMessage(role="user", content="Обсудили кассу №4 и чек на хлеб"))
    db.add_message(sid_a, ChatMessage(role="assistant", content="Записал: касса №4, чек 120 руб."))
    sid_b = db.create_session(mode="run", workdir="/tmp", model="m", provider="p")
    db.add_message(sid_b, ChatMessage(role="user", content="Составь отчёт по расходам"))
    db.add_message(sid_b, ChatMessage(role="assistant", content="Отчёт готов, файл отчёт.md"))
    return db


def test_search_finds_across_sessions(storage):
    search, _ = build_session_tools(storage)
    # FTS5 has no stemming — search a word that appears in both sessions.
    text = search.run({"query": "чек"}, "/tmp")
    assert "Найдено 2" in text
    assert "кассе" in text or "кассу" in text or "касса" in text


def test_search_no_hits(storage):
    search, _ = build_session_tools(storage)
    assert "совпадений нет" in search.run({"query": "внутренний-идентификатор-xyz"}, "/tmp")


def test_search_empty_query_is_error(storage):
    search, _ = build_session_tools(storage)
    assert search.run({"query": "   "}, "/tmp").startswith("Ошибка:")


def test_search_respects_limit(storage, tmp_path):
    db = Storage(tmp_path / "many.sqlite3")
    sid = db.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    for i in range(15):
        db.add_message(sid, ChatMessage(role="user", content=f"игла номер {i}"))
    search, _ = build_session_tools(db)
    text = search.run({"query": "игла", "limit": 5}, "/tmp")
    assert "Найдено 5" in text


def test_read_returns_recent_messages(storage):
    hits = storage.search_sessions("касса", limit=5)
    target = hits[0].session_id
    _, read = build_session_tools(storage)
    text = read.run({"session_id": target}, "/tmp")
    assert "касс" in text
    assert "--- assistant ---" in text


def test_read_missing_session(storage):
    _, read = build_session_tools(storage)
    assert "не найдена" in read.run({"session_id": "no-such-id"}, "/tmp")


def test_read_skips_system_messages(storage):
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="SYSTEM-PROMPT-Текст"))
    storage.add_message(sid, ChatMessage(role="user", content="привет"))
    _, read = build_session_tools(storage)
    text = read.run({"session_id": sid, "limit": 10}, "/tmp")
    assert "SYSTEM-PROMPT-Текст" not in text
    assert "привет" in text


def test_read_trims_huge_messages(storage):
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="Б" * 5000))
    _, read = build_session_tools(storage)
    text = read.run({"session_id": sid}, "/tmp")
    assert "обрезано" in text
