"""Provider tests: usage parsing, tools, streaming, retry on failure.

All network traffic is emulated with httpx.MockTransport — no real requests.
"""

from __future__ import annotations

import json

import httpx
import pytest

from reeve.providers.base import ChatMessage, parse_tool_call, parse_usage
from reeve.providers.openai_compat import OpenAICompatProvider, ProviderError, StreamAggregator


def make_provider(handler: httpx.MockTransport | None = None, **kwargs) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        base_url="https://api.test/v1",
        api_key="test-key",
        model="test-model",
        provider_name="test",
        retry_delay_seconds=0.0,
        transport=handler,
        **kwargs,
    )


def completion_payload(content: str, usage: dict | None = None) -> dict:
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


# ---------------------------------------------------------- usage parsing

def test_parse_usage_full():
    usage = parse_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "total_tokens": 140,
            "prompt_tokens_details": {"cached_tokens": 30},
            "completion_tokens_details": {"reasoning_tokens": 7},
        }
    )
    assert usage.input_tokens == 100
    assert usage.output_tokens == 40
    assert usage.total_tokens == 140
    assert usage.cache_read_tokens == 30
    assert usage.reasoning_tokens == 7
    assert usage.reported is True


def test_parse_usage_without_total_sums_parts():
    usage = parse_usage({"prompt_tokens": 10, "completion_tokens": 4})
    assert usage.total_tokens == 14


def test_parse_usage_missing_is_zero_and_not_reported():
    usage = parse_usage(None)
    assert usage.input_tokens == 0 and usage.total_tokens == 0
    assert usage.reported is False


def test_usage_add_accumulates():
    total = parse_usage({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    total.add(parse_usage({"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}))
    assert (total.input_tokens, total.output_tokens, total.total_tokens) == (11, 7, 18)


# --------------------------------------------------------- plain request

def test_plain_complete_parses_message_and_usage():
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content))
        return httpx.Response(200, json=completion_payload("Привет!"))

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete(
        [ChatMessage(role="user", content="вопрос")],
        tools=[{"type": "function", "function": {"name": "f"}}],
    )
    assert response.message.content == "Привет!"
    assert response.finish_reason == "stop"
    assert response.usage.input_tokens == 10
    assert response.usage.reported is True
    # Request body: model, tools, tool_choice, no stream.
    payload = seen_payloads[0]
    assert payload["model"] == "test-model"
    assert payload["tools"][0]["function"]["name"] == "f"
    assert payload["tool_choice"] == "auto"
    assert "stream" not in payload


def test_plain_complete_with_tool_call():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path": "a.txt"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
            },
        )

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete([ChatMessage(role="user", content="читай")])
    call = response.message.tool_calls[0]
    assert call.name == "read_file"
    assert call.arguments == {"path": "a.txt"}
    assert call.arguments_ok is True


def test_invalid_tool_arguments_flagged():
    raw = {"id": "c1", "function": {"name": "t", "arguments": "{битый json"}}
    call = parse_tool_call(raw)
    assert call.arguments_ok is False
    assert call.arguments == {}


# ---------------------------------------------------------- retry on failure

def test_retry_once_on_server_error():
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(503, json={"error": {"message": "перегрузка"}})
        return httpx.Response(200, json=completion_payload("ок"))

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete([ChatMessage(role="user", content="x")])
    assert response.message.content == "ок"
    assert len(attempts) == 2  # один повтор


def test_retry_exhausted_raises():
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(503, json={"error": {"message": "нет"}})

    provider = make_provider(httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="503"):
        provider.complete([ChatMessage(role="user", content="x")])
    assert len(attempts) == 2  # не больше одного повтора


def test_client_error_no_retry():
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    provider = make_provider(httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="bad key"):
        provider.complete([ChatMessage(role="user", content="x")])
    assert len(attempts) == 1  # 4xx не повторяем


def test_transport_error_retried_once():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("обрыв")
        return httpx.Response(200, json=completion_payload("восстановился"))

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete([ChatMessage(role="user", content="x")])
    assert response.message.content == "восстановился"
    assert len(calls) == 2


# ------------------------------------------------------------------ stream

def sse_bytes(*events: dict, done: bool = True) -> bytes:
    body = "".join(
        f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events
    )
    if done:
        body += "data: [DONE]\n\n"
    return body.encode("utf-8")


def test_stream_aggregates_content_and_usage():
    events = [
        {"choices": [{"delta": {"content": "При"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "вет"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8}},
    ]
    deltas_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload.get("stream_options") == {"include_usage": True}
        return httpx.Response(200, content=sse_bytes(*events), headers={"content-type": "text/event-stream"})

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete(
        [ChatMessage(role="user", content="x")], stream=True, on_delta=deltas_seen.append
    )
    assert response.message.content == "Привет"
    assert deltas_seen == ["При", "вет"]
    assert response.usage.total_tokens == 8
    assert response.finish_reason == "stop"


def test_stream_aggregates_split_tool_call():
    events = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "call_9", "function": {"name": "write_file", "arguments": '{"pa'}}
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": 'th": "b.txt"}'}}
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 4, "total_tokens": 8}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_bytes(*events))

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete([ChatMessage(role="user", content="x")], stream=True)
    call = response.message.tool_calls[0]
    assert call.id == "call_9"
    assert call.name == "write_file"
    assert call.arguments == {"path": "b.txt"}


def test_stream_without_usage_reports_zero():
    events = [{"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]}]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_bytes(*events))

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert response.message.content == "ok"
    assert response.usage.reported is False
    assert response.usage.total_tokens == 0


def test_stream_falls_back_without_stream_options():
    """The endpoint does not know stream_options → retry without it, usage still arrives."""
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        if payload.get("stream_options"):
            return httpx.Response(400, json={"error": {"message": "unknown field stream_options"}})
        return httpx.Response(
            200,
            content=sse_bytes(
                {"choices": [{"delta": {"content": "да"}, "finish_reason": None}]},
                {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}},
            ),
        )

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert response.message.content == "да"
    assert len(payloads) == 2
    assert "stream_options" not in payloads[1]


# ------------------------------------------------------- ping for doctor

def test_ping_models_ok():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(200, json={"data": []})

    provider = make_provider(httpx.MockTransport(handler))
    ok, detail = provider.ping()
    assert ok and "models" in detail


def test_ping_falls_back_to_mini_completion():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json=completion_payload("pong"))

    provider = make_provider(httpx.MockTransport(handler))
    ok, detail = provider.ping()
    assert ok and "мини-запрос" in detail


def test_ping_bad_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "unauthorized"}})

    provider = make_provider(httpx.MockTransport(handler))
    ok, detail = provider.ping()
    assert not ok and "401" in detail


# ------------------------------------------------ StreamAggregator standalone

def test_aggregator_ignores_noise_lines():
    aggregator = StreamAggregator()
    assert aggregator.feed_line(": keep-alive comment") == ""
    assert aggregator.feed_line("data: {битый json") == ""
    assert aggregator.feed_line("data: [DONE]") == ""
    result = aggregator.finish()
    assert result.message.content is None


def test_request_carries_auth_headers():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, json=completion_payload("ок"))

    provider = make_provider(httpx.MockTransport(handler))
    provider.complete([ChatMessage(role="user", content="x")])
    assert seen["authorization"] == "Bearer test-key"
    assert seen["content-type"] == "application/json"


def test_stream_captures_reasoning_content():
    """DeepSeek streams the model's thoughts via reasoning_content —
    they reach on_reasoning and never touch the message content."""
    events = [
        {"choices": [{"delta": {"reasoning_content": "думаю "}, "finish_reason": None}]},
        {"choices": [{"delta": {"reasoning_content": "вслух"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "Ответ"}, "finish_reason": None}]},
    ]
    thoughts: list[str] = []
    deltas_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_bytes(*events), headers={"content-type": "text/event-stream"})

    provider = make_provider(httpx.MockTransport(handler))
    response = provider.complete(
        [ChatMessage(role="user", content="x")], stream=True,
        on_delta=deltas_seen.append, on_reasoning=thoughts.append,
    )
    assert thoughts == ["думаю ", "вслух"]
    assert deltas_seen == ["Ответ"]
    assert response.message.content == "Ответ"


# ------------------------------------------------------- x-ratelimit

def test_rate_limit_headers_are_captured():
    headers = {
        "x-ratelimit-limit-requests": "100",
        "x-ratelimit-remaining-requests": "7",
        "x-ratelimit-reset-requests": "6m0s",
        "x-ratelimit-limit-tokens": "50000",
        "x-ratelimit-remaining-tokens": "40000",
        "x-ratelimit-reset-tokens": "30s",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion_payload("ок"), headers=headers)

    provider = make_provider(httpx.MockTransport(handler))
    provider.complete([ChatMessage(role="user", content="x")])
    snapshot = provider.last_rate_limit
    assert snapshot["requests"] == {"limit": 100, "remaining": 7, "reset_seconds": 360.0}
    assert snapshot["tokens"]["remaining"] == 40000


def test_generic_openrouter_style_headers_are_the_requests_window():
    headers = {
        "x-ratelimit-limit": "20",
        "x-ratelimit-remaining": "3",
        "x-ratelimit-reset": "2027-06-01T00:00:00Z",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion_payload("ок"), headers=headers)

    provider = make_provider(httpx.MockTransport(handler))
    provider.complete([ChatMessage(role="user", content="x")])
    snapshot = provider.last_rate_limit
    assert snapshot["requests"]["remaining"] == 3
    assert snapshot["requests"]["reset_seconds"] > 0  # an instant parsed into seconds
    assert "tokens" not in snapshot


def test_no_rate_limit_headers_mean_no_snapshot():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion_payload("ок"))

    provider = make_provider(httpx.MockTransport(handler))
    provider.complete([ChatMessage(role="user", content="x")])
    assert provider.last_rate_limit is None


def test_a_429_with_only_a_reset_header_waits_for_that_window():
    """No Retry-After, but the window's own reset is known: wait it (capped)."""
    sleeps: list[float] = []
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "slow down"}},
                headers={"x-ratelimit-reset-requests": "1s"},
            )
        return httpx.Response(200, json=completion_payload("прошло"))

    provider = make_provider(httpx.MockTransport(handler))
    import reeve.providers.openai_compat as compat

    real_sleep = compat.time.sleep
    compat.time.sleep = lambda seconds: sleeps.append(seconds)
    try:
        response = provider.complete([ChatMessage(role="user", content="x")])
    finally:
        compat.time.sleep = real_sleep
    assert response.message.content == "прошло"
    assert sleeps == [1.0]
    assert len(attempts) == 2


def test_stream_headers_are_captured_too():
    events = [{"choices": [{"delta": {"content": "ок"}, "finish_reason": None}]}]
    headers = {
        "x-ratelimit-limit-requests": "10",
        "x-ratelimit-remaining-requests": "1",
        "x-ratelimit-reset-requests": "12s",
        "content-type": "text/event-stream",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_bytes(*events), headers=headers)

    provider = make_provider(httpx.MockTransport(handler))
    provider.complete([ChatMessage(role="user", content="x")], stream=True)
    assert provider.last_rate_limit["requests"]["remaining"] == 1
