"""Compression quality pack: anchors, verbatim asks, boundary footer,
and the durable failure/ineffective counters."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.core.context import (  # noqa: E402
    SUMMARY_MARKER,
    CompressionPolicy,
    build_grounding,
    extract_anchors,
)
from reeve.providers.base import ChatMessage, ProviderError  # noqa: E402
from reeve.storage import Storage  # noqa: E402


def big_message(text: str) -> ChatMessage:
    return ChatMessage(role="user", content=text * 200)


def big_transcript(*extra: ChatMessage) -> list[ChatMessage]:
    """System + a wide middle (over any small threshold)."""
    body = [ChatMessage(role="user", content=f"тело диалога номер {i} " * 100) for i in range(10)]
    return [ChatMessage(role="system", content="С")] + body + list(extra)


# ---------------------------------------------------------------- grounding


def middle() -> list[ChatMessage]:
    return [
        ChatMessage(role="user", content="Прочитай src/loop.py и отчёт.md"),
        ChatMessage(role="assistant", content="Смотрю read_file на src/loop.py, класс AgentLoop в деле"),
        ChatMessage(role="user", content="И проверь config_loader на ошибки"),
    ]


def test_extract_anchors_paths_and_identifiers():
    anchors = extract_anchors(middle())
    assert "src/loop.py" in anchors
    assert "отчёт.md" in anchors
    assert "AgentLoop" in anchors
    assert "config_loader" in anchors
    assert len(anchors) == len(set(anchors))  # unique
    # Системные маркеры не становятся якорями.
    assert all(not anchor.startswith("[") for anchor in anchors)


def test_extract_anchors_capped():
    text = " ".join(f"file_{i}.py" for i in range(40))
    anchors = extract_anchors([ChatMessage(role="user", content=text)])
    assert len(anchors) <= 20


def test_grounding_contains_verbatim_asks_and_footer():
    grounding = build_grounding(middle(), tail_start=3)
    assert "[Якоря пропущенной части" in grounding
    assert "[Дословные просьбы владельца]" in grounding
    assert "Прочитай src/loop.py и отчёт.md" in grounding  # verbatim, not paraphrased
    assert "[Границы сжатия] Сообщения 1–3" in grounding
    assert "session_search" in grounding


def test_verbatim_skips_system_wrappers():
    wrapped = [
        ChatMessage(role="user", content="[Сводка предыдущей части диалога]\nстарая сводка"),
        ChatMessage(role="user", content="настоящая просьба владельца"),
    ]
    grounding = build_grounding(wrapped, tail_start=2)
    assert "старая сводка" not in grounding
    assert "настоящая просьба владельца" in grounding


def test_verbatim_capped_per_ask():
    long_ask = "д" * 1000
    grounding = build_grounding([ChatMessage(role="user", content=long_ask)], tail_start=1)
    assert long_ask not in grounding
    assert "…" in grounding


# ------------------------------------------------- summary rides grounding


def test_maybe_compress_summary_carries_grounding():
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=2)
    provider = FakeProvider([assistant_text("Краткая суть диалога.")])
    transcript = [ChatMessage(role="system", content="С")] + middle() + [
        ChatMessage(role="user", content="финальный вопрос владельца")
    ]
    outcome = policy.maybe_compress(transcript, provider)
    assert outcome is not None
    summary = outcome.summary_message.content or ""
    assert summary.startswith(SUMMARY_MARKER)
    assert "src/loop.py" in summary  # anchors ride along
    assert "[Границы сжатия]" in summary


# ---------------------------------------------------------- durable counters


def test_failure_streak_grows_and_blocks_after_limit():
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=2)
    provider = FakeProvider([ProviderError("дешёвый недоступен")] * 5)
    transcript = [ChatMessage(role="system", content="С")] + middle() + [big_message("x")]
    for attempt in range(3):
        assert policy.attempt_compress(transcript, provider) is None
    assert policy.failure_streak == 3
    # Backoff: the fourth attempt does not even call the provider.
    calls_before = len(provider.calls)
    assert policy.attempt_compress(transcript, provider) is None
    assert len(provider.calls) == calls_before


def test_success_resets_failure_streak():
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=2)
    provider = FakeProvider([ProviderError("раз"), assistant_text("сводка")])
    transcript = [ChatMessage(role="system", content="С")] + middle() + [big_message("x")]
    assert policy.attempt_compress(transcript, provider) is None
    outcome = policy.attempt_compress(transcript, provider)
    assert outcome is not None
    assert policy.failure_streak == 0


def test_ineffective_compression_counts_and_squeezes():
    """Post-compression estimate still over budget → the tail shrinks next pass."""
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=4)
    # The summarizer returns huge text so the compressed transcript stays
    # over the threshold (ineffective).
    provider = FakeProvider([assistant_text("С" * 2000)] * 3)
    transcript = big_transcript()
    first = policy.attempt_compress(transcript, provider)
    assert first is not None and policy.ineffective_count == 1
    tail_before = len(first.transcript) - 2  # system + summary
    policy.attempt_compress(transcript, provider)
    assert policy.ineffective_count == 2
    # The third pass carries the squeeze: the tail halves.
    third = policy.attempt_compress(transcript, provider)
    assert third is not None
    tail_after = len(third.transcript) - 2
    assert tail_after < tail_before  # the squeeze halved the tail


def test_counters_round_trip_through_storage(tmp_path):
    storage = Storage(tmp_path / "cs.sqlite3")
    session_id = storage.create_session(mode="oneshot", workdir=str(tmp_path), model="m", provider="p")
    storage.set_context_state(session_id, '{"failure_streak": 2, "ineffective_count": 1}')
    assert storage.context_state(session_id) == {"failure_streak": 2, "ineffective_count": 1}
    assert storage.context_state("нет такой сессии") == {}
    storage.set_context_state(session_id, "")
    assert storage.context_state(session_id) == {}


def test_loop_adopts_persisted_counters_on_restore(tmp_path):
    """A restarted loop resumes the backoff instead of repeating the cycle."""
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.tools import build_registry

    storage = Storage(tmp_path / "adopt.sqlite3")
    session_id = storage.create_session(mode="oneshot", workdir=str(tmp_path), model="m", provider="p")
    storage.set_context_state(session_id, '{"failure_streak": 3, "ineffective_count": 0}')
    registry = build_registry()
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=2)
    loop = AgentLoop(
        provider=FakeProvider([assistant_text("ок")]),
        registry=registry,
        gate=__import__("reeve.approval", fromlist=["ApprovalGate"]).ApprovalGate(
            __import__("reeve.approval", fromlist=["Mode"]).Mode.ONESHOT
        ),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        context_policy=policy,
        compression_provider=FakeProvider([]),
    )
    loop.restore([ChatMessage(role="system", content="С")], session_id)
    assert policy.failure_streak == 3  # adopted
    # The turn runs anyway; compression is in backoff and skips the call.
    loop.run("вопрос")
    assert loop._compression_provider.calls == []
    assert storage.context_state(session_id)["failure_streak"] == 3
