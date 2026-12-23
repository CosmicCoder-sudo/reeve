"""Provider reliability pack tests: classification, backoff, Retry-After,
cost-aware retry skip, and the loop's overflow recovery."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.core.context import CompressionPolicy  # noqa: E402
from reeve.providers.base import ChatMessage, ProviderError  # noqa: E402
from reeve.providers.errors import (  # noqa: E402
    ErrorKind,
    Verdict,
    classify_error,
    jittered_backoff,
    kind_for_status,
    parse_retry_after,
    wait_seconds,
)
from reeve.providers.fallback import FallbackProvider  # noqa: E402
from reeve.providers.openai_compat import OpenAICompatProvider  # noqa: E402


# ------------------------------------------------------------ classifier


def test_parse_retry_after_seconds_and_date():
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after(" 12 ") == 12.0
    assert parse_retry_after("мусор") is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("0") is None  # non-positive means "no hint"
    future = parse_retry_after("Wed, 21 Oct 2099 07:28:00 GMT")
    assert future is not None and future > 0


def test_jittered_backoff_bounds_and_growth():
    seq = iter([0.0, 1.0])  # rng floor: low end, then high end
    low = jittered_backoff(0, rng=lambda a, b: a)
    high = jittered_backoff(0, rng=lambda a, b: b)
    assert 0 < low <= high
    assert jittered_backoff(3, rng=lambda a, b: b) <= 20.0  # capped
    # Attempt growth: attempt 3 low end exceeds attempt 1 high end.
    assert jittered_backoff(3, rng=lambda a, b: a) > jittered_backoff(1, rng=lambda a, b: b)


def test_wait_seconds_honors_hint_and_cap():
    assert wait_seconds(0, 7.0) == 7.0
    assert wait_seconds(0, 500.0) is None  # hint longer than the cap → rotate
    backoff = wait_seconds(0, None)
    assert backoff is not None and backoff > 0


def test_classify_provider_error_kinds():
    matrix = [
        (ProviderError("нет сети", kind="network"), ErrorKind.NETWORK, Verdict.RETRY),
        (ProviderError("429: много", kind="rate_limit", retry_after=5.0), ErrorKind.RATE_LIMIT, Verdict.RETRY),
        (ProviderError("429: долго", kind="rate_limit", retry_after=120.0), ErrorKind.RATE_LIMIT, Verdict.ROTATE),
        (ProviderError("ключ", kind="auth"), ErrorKind.AUTH, Verdict.ABORT),
        (ProviderError("длинно", kind="context_length"), ErrorKind.CONTEXT_LENGTH, Verdict.COMPRESS),
        (ProviderError("фильтр", kind="content_filter"), ErrorKind.CONTENT_FILTER, Verdict.ABORT),
        (ProviderError("5xx", kind="server"), ErrorKind.SERVER, Verdict.RETRY),
        (ProviderError("пусто", kind="empty"), ErrorKind.EMPTY, Verdict.FALLBACK),
    ]
    for exc, kind, verdict in matrix:
        classified = classify_error(exc)
        assert classified.kind is kind, exc
        assert classified.verdict is verdict, exc


def test_classify_plain_exception():
    classified = classify_error(ConnectionError("refused"))
    assert classified.kind is ErrorKind.NETWORK
    assert classified.retryable is True
    assert classify_error(ValueError("??")).kind is ErrorKind.UNKNOWN


def test_kind_for_status_body_phrases():
    assert kind_for_status(400, "This model's maximum context length is 8192 tokens") is ErrorKind.CONTEXT_LENGTH
    assert kind_for_status(400, "request blocked by policy") is ErrorKind.CONTENT_FILTER
    assert kind_for_status(401, "invalid key") is ErrorKind.AUTH
    assert kind_for_status(429, "slow down") is ErrorKind.RATE_LIMIT
    assert kind_for_status(503, "unavailable") is ErrorKind.SERVER
    assert kind_for_status(400, "что-то иное") is ErrorKind.UNKNOWN


# ------------------------------------------------- provider with MockTransport


def make_provider(handler, **kwargs) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        base_url="http://fake",
        api_key="k",
        model="m",
        transport=httpx.MockTransport(handler),
        retry_delay_seconds=0.0,
        **kwargs,
    )


def test_429_retry_after_is_honored(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("reeve.providers.openai_compat.time.sleep", sleeps.append)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": {"message": "стоп"}}, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ок"}}]})

    response = make_provider(handler).complete([ChatMessage(role="user", content="привет")])
    assert response.message.content == "ок"
    assert calls["n"] == 2
    assert sleeps == [3.0]  # the server's hint, not the default backoff


def test_429_long_hint_fails_without_retry(monkeypatch):
    monkeypatch.setattr("reeve.providers.openai_compat.time.sleep", lambda s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, json={"error": {"message": "нет"}}, headers={"Retry-After": "3600"})

    with pytest.raises(ProviderError) as excinfo:
        make_provider(handler).complete([ChatMessage(role="user", content="привет")])
    assert calls["n"] == 1  # a one-hour wait is not honored — rotate instead
    assert excinfo.value.retry_after == 3600.0
    assert excinfo.value.kind == "rate_limit"


def test_context_length_error_is_classified():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "maximum context length exceeded"}})

    with pytest.raises(ProviderError) as excinfo:
        make_provider(handler).complete([ChatMessage(role="user", content="привет")])
    assert excinfo.value.kind == "context_length"
    assert excinfo.value.status_code == 400
    assert classify_error(excinfo.value).verdict is Verdict.COMPRESS


def test_oversized_payload_skips_retry(monkeypatch):
    monkeypatch.setattr("reeve.providers.openai_compat.time.sleep", lambda s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": {"message": "перегрузка"}})

    big = "x" * 300_000  # over the 256 KiB cost-aware threshold
    with pytest.raises(ProviderError):
        make_provider(handler).complete([ChatMessage(role="user", content=big)])
    assert calls["n"] == 1  # no second huge request on a dying endpoint


# ------------------------------------------------------------ loop: overflow


def make_loop(tmp_path, provider, policy=None, compression_provider=None):
    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry

    registry = build_registry()
    storage = Storage(tmp_path / "ovf.sqlite3")
    return AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        context_policy=policy,
        compression_provider=compression_provider,
    )


def test_loop_recovers_from_context_length_error(tmp_path):
    """A context-length rejection triggers one forced compression + retry."""
    policy = CompressionPolicy(threshold_tokens=10_000, keep_recent=2)
    overflow = ProviderError("prompt too long", kind="context_length")
    provider = FakeProvider([overflow, assistant_text("готово")])
    compressor = FakeProvider([assistant_text("сжатая сводка диалога")])
    loop = make_loop(tmp_path, provider, policy, compression_provider=compressor)
    # Pad the transcript so the policy has a middle to compress.
    for i in range(6):
        loop._transcript.append(ChatMessage(role="user", content=f"сообщение {i} " * 20))
    result = loop.run("финальный вопрос")
    assert result.completed is True
    assert result.exit_reason == "final_text"
    assert compressor.calls, "сжатие должно было выполниться"
    # The retry went to the provider with the compressed transcript (summary on board).
    assert any("сжатая сводка" in (m.content or "") for m in provider.calls[-1])


def test_loop_overflow_recovery_only_once(tmp_path):
    """A second context-length rejection after recovery fails honestly."""
    policy = CompressionPolicy(threshold_tokens=10_000, keep_recent=2)
    provider = FakeProvider([
        ProviderError("prompt too long", kind="context_length"),
        ProviderError("prompt too long again", kind="context_length"),
    ])
    compressor = FakeProvider([assistant_text("сводка")])
    loop = make_loop(tmp_path, provider, policy, compression_provider=compressor)
    for i in range(6):
        loop._transcript.append(ChatMessage(role="user", content=f"текст {i} " * 20))
    result = loop.run("вопрос")
    assert result.completed is False
    assert result.exit_reason == "provider_error"
    assert compressor.calls and len(compressor.calls) == 1  # forced once


def test_loop_report_carries_failover_notices(tmp_path):
    """Failover notices from the fallback chain surface in the run report."""
    primary = FakeProvider(
        [ProviderError("лежит", retryable=True, kind="network"), assistant_text("ответ резервного")],
        model="main", provider_name="main",
    )
    backup = FakeProvider([assistant_text("ответ резервного")], model="backup", provider_name="backup")
    chain = FallbackProvider(primary, backup, cooldown_seconds=600)
    loop = make_loop(tmp_path, chain)
    result = loop.run("вопрос")
    assert result.completed is True
    assert result.failovers == ["переключение на backup (network)"]
    assert result.report["failovers"] == ["переключение на backup (network)"]
