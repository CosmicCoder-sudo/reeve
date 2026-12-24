"""Post-turn self-review: memory consolidation without touching the dialog."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from reeve.config import Config, Settings  # noqa: E402
from reeve.core.review import (  # noqa: E402
    parse_review_operations,
    review_turn,
    spawn_review,
)
from reeve.providers.base import ChatMessage, ProviderResponse, Usage  # noqa: E402
from reeve.storage import Storage  # noqa: E402


def make_settings(tmp_path, self_review=True) -> Settings:
    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.memory.self_review = self_review
    settings = Settings(config=config, config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")
    return settings


class StubProvider:
    def __init__(self, answer, usage=None):
        self.answer = answer
        self.usage = usage if usage is not None else Usage(input_tokens=40, output_tokens=6, total_tokens=46)
        self.calls: list[list[ChatMessage]] = []

    def complete(self, messages, tools=None, **kwargs):
        self.calls.append(list(messages))
        return ProviderResponse(message=ChatMessage(role="assistant", content=self.answer), usage=self.usage)


def test_parse_operations_strict():
    good = json.dumps({"operations": [
        {"op": "add", "text": "Владелец предпочитает тёмную тему"},
        {"op": "patch", "text": "не для самопросмотра"},  # patch stays the owner's tool
        {"op": "remove", "text": "x"},                      # ditto
        {"op": "add", "text": ""},                          # empty → dropped
        "мусор",
    ]})
    ops = parse_review_operations(good)
    assert ops == [{"op": "add", "text": "Владелец предпочитает тёмную тему"}]
    # Fenced, prefixed, and garbage answers all parse to nothing or to the JSON inside.
    assert parse_review_operations(f"```json\n{good}\n```") == ops
    assert parse_review_operations("просто текст без JSON") == []
    assert parse_review_operations("{\"operations\": []}") == []
    assert parse_review_operations("") == []


def test_review_applies_to_memory_and_records_spend(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    memory_dir = tmp_path / "memory"
    settings.config.memory.path = str(memory_dir)
    stub = StubProvider(json.dumps({"operations": [
        {"op": "add", "text": "Проект называется Рив; владелец — Дмитрий"}]}))
    import reeve.core.review as review

    monkeypatch.setattr(review, "_ask_reviewer", lambda s, c: (stub.answer, stub.usage))
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")

    review_turn(settings, storage, sid, [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="Мой проект называется Рив, меня зовут Дмитрий"),
        ChatMessage(role="assistant", content="Запомнил, спасибо!"),
    ])
    memory_file = memory_dir / "MEMORY.md"
    assert memory_file.exists()
    assert "Рив" in memory_file.read_text(encoding="utf-8")
    # The spend landed as its own turn row (stats stay honest).
    turns = storage.get_turns(sid) if hasattr(storage, "get_turns") else []
    rows = storage.list_turns(sid) if hasattr(storage, "list_turns") else turns
    del rows, turns
    conn = storage._conn
    row = conn.execute("SELECT total_tokens, exit_reason FROM turns WHERE session_id=?", (sid,)).fetchall()
    assert any(r[1] == "self_review" and r[0] == 46 for r in row)
    storage.close()


def test_review_silent_on_garbage(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    settings.config.memory.path = str(tmp_path / "memory")
    stub = StubProvider("я не понял запрос")
    import reeve.core.review as review

    monkeypatch.setattr(review, "_ask_reviewer", lambda s, c: (stub.answer, stub.usage))
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    review_turn(settings, storage, sid, [
        ChatMessage(role="user", content="привет"),
        ChatMessage(role="assistant", content="привет!"),
    ])
    assert not (tmp_path / "memory" / "MEMORY.md").exists()  # nothing worth saving
    conn = storage._conn
    row = conn.execute("SELECT total_tokens FROM turns WHERE session_id=? AND exit_reason='self_review'", (sid,)).fetchone()
    assert row is not None  # the spend still lands
    storage.close()


def test_spawn_review_disabled_is_noop(tmp_path):
    settings = make_settings(tmp_path, self_review=False)
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    spawn_review(settings, storage, sid, [ChatMessage(role="user", content="x")])
    time.sleep(0.2)  # a thread would have run by now
    assert not (tmp_path / "memory" / "MEMORY.md").exists()
    storage.close()


def test_spawn_review_runs_daemon(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    settings.config.memory.path = str(tmp_path / "memory")
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    done = threading.Event()
    stub = StubProvider(json.dumps({"operations": [{"op": "add", "text": "факт из хода"}]}))
    import reeve.core.review as review

    monkeypatch.setattr(review, "_ask_reviewer", lambda s, c: (stub.answer, stub.usage))
    orig_review = review.review_turn

    def traced(*a, **k):
        orig_review(*a, **k)
        done.set()

    monkeypatch.setattr(review, "review_turn", traced)
    spawn_review(settings, storage, sid, [
        ChatMessage(role="user", content="факт"),
        ChatMessage(role="assistant", content="ок"),
    ])
    assert done.wait(timeout=10)
    assert "факт из хода" in (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    storage.close()
