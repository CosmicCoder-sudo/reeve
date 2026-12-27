"""Turn liveness: a stream that stalls, dies or trickles forever ends
honestly, with the part of the answer that did arrive — and a model that
repeats one call to no effect is told so.

No network: httpx.MockTransport streams from generators that sleep.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.loop import EXIT_PROVIDER_ERROR, EXIT_FINAL_TEXT, LoopResult, AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.core.turn_exit import EX_CONFIG, EX_TEMPFAIL, exit_class, exit_code  # noqa: E402
from reeve.providers.base import ChatMessage, ProviderError, ProviderResponse  # noqa: E402
from reeve.providers.fallback import FallbackProvider  # noqa: E402
from reeve.providers.openai_compat import OpenAICompatProvider, StreamAggregator  # noqa: E402
from reeve.tools import build_registry  # noqa: E402
from reeve.tools.registry import Tool, json_object_schema  # noqa: E402

# Budgets for the tests: small, with slack against a slow machine.
IDLE = 0.2
FIRST = 0.5


def sse(*events: dict, done: bool = False) -> bytes:
    body = "".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events)
    return (body + ("data: [DONE]\n\n" if done else "")).encode("utf-8")


def piece(text: str) -> bytes:
    return sse({"choices": [{"delta": {"content": text}, "finish_reason": None}]})


def make_provider(handler, **budgets) -> OpenAICompatProvider:
    budgets = {"timeout_seconds": IDLE, "first_token_seconds": FIRST, **budgets}
    return OpenAICompatProvider(
        base_url="https://api.test/v1", api_key="k", model="m", provider_name="test",
        retry_delay_seconds=0.0, transport=httpx.MockTransport(handler), **budgets,
    )


def streaming(handler) -> httpx.Response:
    return httpx.Response(200, content=handler(), headers={"content-type": "text/event-stream"})


def readers_alive() -> int:
    return sum(1 for t in threading.enumerate() if t.name == "reeve-stream-reader")


# ------------------------------------------------------------- the stream

def test_the_first_fragment_may_take_longer_than_any_silence_later():
    """A reasoning model writes nothing while it thinks: that wait is not a stall."""
    requests: list[int] = []

    def body():
        requests.append(1)
        time.sleep(0.35)  # longer than the idle budget, shorter than the first-token one
        yield piece("думал ")
        yield piece("долго") + sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}, done=True)

    provider = make_provider(lambda request: streaming(body))
    response = provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert response.message.content == "думал долго"
    assert requests == [1]


def test_a_silence_after_the_answer_started_is_a_stall():
    requests: list[int] = []
    deltas: list[str] = []

    def body():
        requests.append(1)
        yield piece("Часть ответа")
        time.sleep(1.5)  # the connection is there, the words stopped coming
        yield piece(" никогда не прочитается")

    provider = make_provider(lambda request: streaming(body))
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        provider.complete([ChatMessage(role="user", content="x")], stream=True, on_delta=deltas.append)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0  # cut by the idle budget, not by the generator's silence
    assert caught.value.kind == "stalled"
    assert "остановился" in str(caught.value) and "12 знаков" in str(caught.value)
    assert caught.value.partial.message.content == "Часть ответа"
    assert requests == [1]  # never re-sent: the part is already on the screen
    assert deltas == ["Часть ответа"]


def test_keep_alive_lines_before_the_first_fragment_are_not_life():
    requests: list[int] = []

    def body():
        requests.append(1)
        for _ in range(10):  # a proxy's heartbeats while the upstream says nothing
            yield b": keep-alive\n\n"
            time.sleep(0.05)

    provider = make_provider(lambda request: streaming(body))
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert time.monotonic() - started < 2 * FIRST + 0.5
    assert "не прислал ни одного фрагмента" in str(caught.value)
    assert caught.value.kind == "network"
    assert len(requests) == 2  # nothing was shown yet: one more try was fair
    time.sleep(0.3)
    assert readers_alive() == 0  # the reader of the abandoned stream is gone


def test_keep_alive_lines_after_the_first_fragment_do_not_hide_a_stall():
    def body():
        yield piece("начало")
        for _ in range(20):
            yield b": keep-alive\n\n"
            time.sleep(0.05)

    provider = make_provider(lambda request: streaming(body))
    with pytest.raises(ProviderError) as caught:
        provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert caught.value.kind == "stalled"
    assert caught.value.partial.message.content == "начало"


def test_a_stream_that_trickles_forever_ends_at_its_lifetime_cap():
    def body():
        for _ in range(40):  # alive, never silent — and never done
            yield piece("шаг ")
            time.sleep(0.04)

    provider = make_provider(lambda request: streaming(body), stream_max_seconds=0.5)
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert time.monotonic() - started < 1.2
    assert "шёл дольше" in str(caught.value)
    assert caught.value.kind == "stalled"
    assert caught.value.partial.message.content.startswith("шаг шаг ")


def test_a_connection_cut_after_the_answer_started_is_not_retried():
    requests: list[int] = []

    def body():
        requests.append(1)
        yield piece("Пол")
        raise httpx.ReadError("обрыв соединения")
        yield b""  # unreachable: makes this a generator

    provider = make_provider(lambda request: streaming(body))
    with pytest.raises(ProviderError) as caught:
        provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert requests == [1]
    assert caught.value.kind == "stalled"
    assert "оборвалась посреди ответа" in str(caught.value)
    assert caught.value.partial.message.content == "Пол"


def test_before_any_fragment_a_network_error_still_gets_its_retry():
    requests: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(1)
        if len(requests) == 1:
            raise httpx.ConnectError("мгновенный обрыв")
        return streaming(lambda: iter([piece("со второй попытки") + sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}, done=True)]))

    provider = make_provider(handler)
    response = provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert response.message.content == "со второй попытки"
    assert len(requests) == 2


def test_a_thought_counts_as_the_answer_having_started():
    events = [
        {"choices": [{"delta": {"reasoning_content": "думаю"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "ответ"}, "finish_reason": None}]},
    ]
    aggregator = StreamAggregator()
    assert aggregator.started is False
    aggregator.feed_line("data: " + json.dumps(events[0]))
    assert aggregator.started is True  # the owner already sees the thoughts
    aggregator.feed_line("data: " + json.dumps(events[1]))
    assert aggregator.progresses == 2


# ------------------------------------------------------------- the budgets

def test_the_first_fragment_budget_is_never_below_the_silence_budget():
    provider = make_provider(lambda request: streaming(lambda: iter([b""])), first_token_seconds=0.05)
    assert provider._first_token_seconds == IDLE


def test_budgets_reach_the_sockets():
    """Plain requests too: a reasoning model holds the whole answer until it is done."""
    provider = OpenAICompatProvider(base_url="https://api.test/v1", api_key="k", model="m")
    assert provider._client.timeout.connect == 120.0
    assert provider._client.timeout.read == 300.0
    assert provider._stream_max_seconds == 3600.0


def test_config_carries_the_budgets_into_the_provider():
    from reeve.runtime import make_provider

    settings = Settings(config=Config(), config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")
    assert settings.config.provider.first_token_seconds == 300.0
    assert settings.config.provider.stream_max_seconds == 3600.0
    settings.config.provider.first_token_seconds = 900.0
    settings.config.provider.stream_max_seconds = 0.0  # unbounded
    provider = make_provider(settings)
    assert provider._first_token_seconds == 900.0
    assert provider._client.timeout.read == 900.0
    assert provider._stream_max_seconds == 0.0


def test_a_stalled_stream_does_not_rotate_to_the_backup():
    """The part that arrived is on the screen; a second endpoint would show it twice."""
    primary = FakeProvider([ProviderError("остановился", kind="stalled")])
    backup = FakeProvider([assistant_text("запасной ответ")])
    chain = FallbackProvider(primary, backup)
    with pytest.raises(ProviderError) as caught:
        chain.complete([ChatMessage(role="user", content="x")], stream=True)
    assert caught.value.kind == "stalled"
    assert backup.calls == []  # never asked
    assert chain.consume_failover_notices() == []


# --------------------------------------------------------------- the loop

def _loop(provider, tmp_path) -> AgentLoop:
    from reeve.storage import Storage

    registry = build_registry()  # the built-in set: tests may add a tool on top
    return AgentLoop(
        provider=provider, registry=registry, gate=ApprovalGate(Mode.ONESHOT),
        storage=Storage(tmp_path / "test.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry), workdir=tmp_path,
    )


def _stall(text: str, **extra) -> ProviderError:
    return ProviderError(
        "Поток ответа остановился: 120 с без новых фрагментов. Успело прийти 15 знаков ответа.",
        kind="stalled",
        partial=ProviderResponse(message=ChatMessage(role="assistant", content=text, **extra)),
    )


def test_the_part_of_an_answer_that_arrived_is_kept_and_delivered(tmp_path):
    from reeve.core.loop import _STALL_NOTE, _STALL_TAIL

    provider = FakeProvider([_stall("Половина ответа")])
    loop = _loop(provider, tmp_path)
    result = loop.run("расскажи")
    assert result.final_text == f"Половина ответа\n\n{_STALL_NOTE}"
    assert result.completed is False
    assert result.exit_reason == EXIT_PROVIDER_ERROR
    assert result.error_kind == "stalled"
    assert "остановился" in result.error
    # Stored with the cut mark: the model and the owner both see it was cut.
    stored = loop._transcript[-1]
    assert stored.role == "assistant" and stored.content == "Половина ответа" + _STALL_TAIL
    assert loop._storage.get_messages(result.session_id)[-1].content == stored.content
    # A wall the moment is bad, not the provider: exit 75, a re-run may work.
    assert exit_class(result) == "provider_transient"
    assert exit_code(result) == EX_TEMPFAIL


def test_a_call_the_stream_cut_midway_is_never_executed(tmp_path):
    partial = ProviderResponse(
        message=ChatMessage(
            role="assistant", content="Смотрю файл…",
            tool_calls=[{"id": "call_1", "name": "write_file", "arguments": {"path": "x", "content": "y"}, "arguments_ok": True}],
        )
    )
    loop = _loop(FakeProvider([ProviderError("оборвалась", kind="stalled", partial=partial)]), tmp_path)
    (tmp_path / "x").write_text("исходное", encoding="utf-8")
    result = loop.run("запиши")
    assert result.tools_run == 0
    assert (tmp_path / "x").read_text(encoding="utf-8") == "исходное"
    assert result.final_text.startswith("Смотрю файл…")
    assert all(m.role != "tool" for m in loop._transcript)


def test_a_stall_before_any_text_is_a_plain_provider_error(tmp_path):
    loop = _loop(FakeProvider([_stall("   ")]), tmp_path)
    result = loop.run("расскажи")
    assert result.final_text == ""
    assert result.exit_reason == EXIT_PROVIDER_ERROR
    assert result.error_kind == "stalled"
    assert loop._transcript[-1].role == "user"  # nothing was stored as an answer


@pytest.mark.parametrize(
    ("kind", "text", "expected"),
    [
        ("auth", "bad key", "provider_terminal"),
        ("stalled", "поток остановился", "provider_transient"),
        ("network", "нет ответа", "provider_transient"),
        ("rate_limit", "slow down", "provider_transient"),
        ("context_length", "too long", "provider_unknown"),  # no keyword, no transient set: text decides
        ("", "Провайдер вернул HTTP 503: overloaded", "provider_transient"),  # the old text read
    ],
)
def test_the_taxonomy_reads_the_error_kind_before_the_text(kind, text, expected):
    result = LoopResult(final_text="", completed=False, exit_reason=EXIT_PROVIDER_ERROR,
                        error=text, error_kind=kind)
    assert exit_class(result) == expected
    assert exit_code(result) == (EX_CONFIG if expected == "provider_terminal" else EX_TEMPFAIL if expected == "provider_transient" else 1)


# --------------------------------------------------------- repeated calls

def _ping_tool(results) -> Tool:
    def run(args, workdir):
        return results(args) if callable(results) else results

    return Tool(
        name="ping", description="проба", parameters=json_object_schema({"n": {"type": "integer"}}, []),
        approval=lambda args, workdir: None, run=run,
    )


def _ping_loop(tmp_path, results, calls: list[str]):
    loop = _loop(FakeProvider([assistant_tool("ping", {"n": 1}, f"call_{i}") for i in range(len(calls))]
                              + [assistant_text("готово")]), tmp_path)
    loop._registry.register(_ping_tool(results))
    assert loop.run("повторяй").exit_reason == EXIT_FINAL_TEXT
    return [m.content for m in loop._transcript if m.role == "tool"]


def test_the_same_call_with_the_same_result_is_named_as_a_loop(tmp_path):
    from reeve.core.loop import _REPEAT_LOOP, _REPEAT_STEER

    texts = _ping_loop(tmp_path, "pong", list(range(4)))
    assert _REPEAT_STEER not in texts[0] and _REPEAT_LOOP.format(count=3) not in texts[0]
    assert texts[1].endswith(_REPEAT_STEER)  # right after itself: the familiar warning
    assert texts[2].endswith(_REPEAT_LOOP.format(count=3))
    assert texts[3].endswith(_REPEAT_LOOP.format(count=4))


def test_the_same_call_with_a_new_result_is_work_not_a_loop(tmp_path):
    counter = {"n": 0}

    def poll(args):
        counter["n"] += 1
        return f"вывод {counter['n']}"

    texts = _ping_loop(tmp_path, poll, list(range(5)))
    assert texts == [f"вывод {n}" for n in range(1, 6)]  # not a word of warning


def test_an_identical_outcome_is_named_from_the_third_even_when_not_back_to_back(tmp_path):
    from reeve.core.loop import _REPEAT_LOOP, _REPEAT_STEER

    # ping, read, ping, read, ping — the same pong three times, never twice in a row.
    script = [assistant_tool(name, {"n": 1} if name == "ping" else {"path": "a"}, f"call_{i}")
              for i, name in enumerate(["ping", "read_file", "ping", "read_file", "ping"])]
    loop = _loop(FakeProvider(script + [assistant_text("готово")]), tmp_path)
    loop._registry.register(_ping_tool("pong"))
    (tmp_path / "a").write_text("содержимое", encoding="utf-8")
    assert loop.run("чередуй").exit_reason == EXIT_FINAL_TEXT
    texts = [m.content for m in loop._transcript if m.role == "tool"]
    ping_results, read_results = [texts[0], texts[2], texts[4]], [texts[1], texts[3]]
    assert ping_results[0] == "pong" and read_results[0] == "содержимое"
    # A second identical outcome is not named unless it follows its twin directly.
    assert ping_results[1] == "pong" and read_results[1] == "содержимое"
    assert _REPEAT_STEER not in ping_results[1]
    assert ping_results[2].endswith(_REPEAT_LOOP.format(count=3))
