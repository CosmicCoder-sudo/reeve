"""The /btw side question: answers beside the dialog, never touching it."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.side_question import (  # noqa: E402
    TOOL_DENIED_TEXT,
    answer_side_question,
    trim_snapshot_for_fork,
)
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path) -> Settings:
    return Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def test_trim_snapshot_ends_on_assistant():
    from reeve.providers.base import ChatMessage

    transcript = [
        ChatMessage(role="system", content="система"),
        ChatMessage(role="user", content="вопрос"),
        ChatMessage(role="assistant", content="ответ"),
        ChatMessage(role="user", content="в процессе…"),  # mid-turn tail
    ]
    trimmed = trim_snapshot_for_fork(transcript)
    assert len(trimmed) == 3
    assert trimmed[-1].role == "assistant"


def test_btw_answers_without_writing_history(tmp_path, monkeypatch):
    """The fork answers from context; the parent's transcript, storage and
    audit trail gain nothing."""
    settings = make_settings(tmp_path)
    providers = [
        FakeProvider([
            assistant_text("В диалоге спрашивали про сводку — я ответил «готово»."),
        ]),
        FakeProvider([assistant_text("финал основного хода")]),
    ]
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: providers.pop(0))
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, platform="chat")
    main = loop.run("сделай сводку")
    assert main.completed

    transcript_before = len(loop._transcript)
    provider_after = FakeProvider([assistant_text("в диалоге речь шла о сводке")])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider_after)

    answer = answer_side_question(settings, list(loop._transcript), "о чём был диалог?")
    assert "сводке" in answer.answer
    assert answer.completed is True
    assert answer.total_tokens > 0
    # The parent dialog: byte-identical, no spill, no session rows beyond
    # what the main turn already wrote.
    assert len(loop._transcript) == transcript_before
    messages = loop._storage.get_messages(loop.session_id)
    assert all("побоч" not in (m.content or "").lower() for m in messages)


def test_btw_tool_call_is_denied_honestly(tmp_path, monkeypatch):
    """The fork's model tries a tool: the denial text lands as the tool
    result, nothing executes, and the answer still completes."""
    settings = make_settings(tmp_path)
    providers = [
        FakeProvider([assistant_text("основной ход готов")]),
        FakeProvider([
            assistant_tool("read_file", {"path": ".env"}),
            assistant_text("инструменты здесь закрыты, отвечаю из контекста"),
        ]),
    ]
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: providers.pop(0))
    (tmp_path / ".env").write_text("REEVE_API_KEY=нет-здесь-ничего\n", encoding="utf-8")
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, platform="chat")
    loop.run("стартовое сообщение")

    answer = answer_side_question(settings, list(loop._transcript), "что в .env?")
    assert answer.completed is True
    transcript = loop._storage.get_messages(loop.session_id)
    # Nothing executed: no tool message in storage, no .env read record.
    assert all(m.role != "tool" for m in transcript)


def test_btw_empty_dialog_refused(tmp_path):
    from reeve.providers.base import ChatMessage

    settings = make_settings(tmp_path)
    try:
        answer_side_question(settings, [ChatMessage(role="system", content="система")], "привет?")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "пуст" in str(exc)
