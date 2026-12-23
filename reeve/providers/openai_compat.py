"""OpenAI-compatible provider built on httpx.

Works with any endpoint speaking the chat.completions format: Yandex AI
Studio, GigaChat, DeepSeek, Ollama, etc. Supports tool calls (tools /
tool_calls), plain and streaming modes, token-usage parsing from both,
and a single retry on network or server failures.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from reeve.providers.base import (
    ChatMessage,
    ProviderError,
    ProviderResponse,
    Usage,
    parse_tool_call,
    parse_usage,
)
from reeve.providers.errors import kind_for_status, parse_retry_after, wait_seconds

# Statuses where retrying the request once makes sense.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# Cost-aware retry: when the payload is already this large, the second
# attempt on a dying endpoint costs real money for little hope — fail
# immediately and let the fallback chain decide instead.
_COST_AWARE_RETRY_BYTES = 262_144


class OpenAICompatProvider:
    """A chat.completions adapter. One instance — one httpx client."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        provider_name: str = "openai-compatible",
        timeout_seconds: float = 120.0,
        retry_delay_seconds: float = 1.5,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._provider_name = provider_name
        self._retry_delay = retry_delay_seconds
        self._client = httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=timeout_seconds,
            transport=transport,
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def provider_name(self) -> str:
        return self._provider_name

    # ------------------------------------------------------------------ API

    def complete(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        on_delta: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
    ) -> ProviderResponse:
        """A single chat.completions request; stream=True — SSE with text deltas.

        on_reasoning receives the model-thought stream (reasoning_content),
        which never becomes part of the message content."""
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [message.to_wire() for message in messages],
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            return self._complete_streaming(payload, on_delta, on_reasoning)
        return self._complete_plain(payload)

    def ping(self) -> tuple[bool, str]:
        """Connectivity check for `reeve doctor`: /models first, then a mini request."""
        try:
            response = self._client.get("/models")
        except httpx.TransportError as exc:
            return False, f"нет связи с {self._base_url}: {exc}"
        if response.status_code == 200:
            return True, "эндпоинт отвечает (/models 200)"
        if response.status_code in (401, 403):
            return False, f"ключ не принят (HTTP {response.status_code})"
        # Not every endpoint has /models — check the model call itself with a minimal request.
        try:
            check = self._client.post(
                "/chat/completions",
                json={
                    "model": self._model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                },
            )
        except httpx.TransportError as exc:
            return False, f"нет связи с {self._base_url}: {exc}"
        if check.status_code < 400:
            return True, "эндпоинт отвечает (мини-запрос прошёл)"
        if check.status_code in (401, 403):
            return False, f"ключ не принят (HTTP {check.status_code})"
        return False, self._error_text(check)

    # ------------------------------------------------------- plain response

    def _complete_plain(self, payload: dict[str, Any]) -> ProviderResponse:
        response = self._post(payload)
        data = self._decode_json(response)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(
                f"Провайдер вернул ответ без choices: {json.dumps(data, ensure_ascii=False)[:300]}",
                kind="empty",
            )
        choice = choices[0]
        message = ChatMessage.from_completion(choice.get("message") or {})
        usage = parse_usage(data.get("usage"))
        return ProviderResponse(message=message, usage=usage, finish_reason=choice.get("finish_reason"))

    # ------------------------------------------------------------ SSE stream

    def _complete_streaming(
        self,
        payload: dict[str, Any],
        on_delta: Callable[[str], None] | None,
        on_reasoning: Callable[[str], None] | None = None,
    ) -> ProviderResponse:
        try:
            return self._stream_once(payload, on_delta, on_reasoning)
        except ProviderError as first_error:
            # Some endpoints do not know stream_options — retry without it.
            if "stream_options" in str(first_error) and payload.get("stream_options"):
                payload = {k: v for k, v in payload.items() if k != "stream_options"}
                return self._stream_once(payload, on_delta, on_reasoning)
            raise

    def _stream_once(
        self,
        payload: dict[str, Any],
        on_delta: Callable[[str], None] | None,
        on_reasoning: Callable[[str], None] | None = None,
    ) -> ProviderResponse:
        attempt = 0
        payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        while True:
            aggregator = StreamAggregator(on_reasoning=on_reasoning)  # on retry, collect from scratch
            try:
                with self._client.stream("POST", "/chat/completions", json=payload) as response:
                    if response.status_code >= 400:
                        response.read()
                        raise self._http_error(response)
                    for line in response.iter_lines():
                        text_delta = aggregator.feed_line(line)
                        if text_delta and on_delta is not None:
                            on_delta(text_delta)
            except httpx.TransportError as exc:
                if attempt == 0:
                    attempt += 1
                    time.sleep(self._retry_delay)
                    continue
                raise ProviderError(f"Сеть недоступна: {exc}", kind="network") from exc
            except ProviderError as exc:
                if (
                    getattr(exc, "retryable", False)
                    and attempt == 0
                    and payload_bytes <= _COST_AWARE_RETRY_BYTES
                ):
                    attempt += 1
                    time.sleep(self._retry_delay)
                    continue
                raise
            break
        return aggregator.finish()

    # ------------------------------------------------------------- helpers

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        """POST /chat/completions with a single retry on network or server failure.

        The retry honors the server's Retry-After (capped; a longer hint
        fails immediately so the caller can rotate), falls back to a
        jittered backoff, and is skipped altogether for oversized payloads
        (cost-aware: a second huge request on a dying endpoint is waste).
        """
        attempt = 0
        payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        retry_after: float | None = None
        while True:
            try:
                response = self._client.post("/chat/completions", json=payload)
            except httpx.TransportError as exc:
                if attempt == 0:
                    attempt += 1
                    time.sleep(self._retry_delay)
                    continue
                raise ProviderError(f"Сеть недоступна: {exc}", kind="network") from exc
            if response.status_code in _RETRYABLE_STATUSES and attempt == 0 and payload_bytes <= _COST_AWARE_RETRY_BYTES:
                attempt += 1
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                delay = wait_seconds(attempt, retry_after)
                if delay is None:  # hint longer than the cap — rotate instead
                    raise self._http_error(response)
                time.sleep(delay)
                continue
            if response.status_code >= 400:
                raise self._http_error(response)
            return response

    def _http_error(self, response: httpx.Response) -> ProviderError:
        """A structured ProviderError from an HTTP error response."""
        status = response.status_code
        text = self._error_text(response)
        return ProviderError(
            text,
            retryable=status in _RETRYABLE_STATUSES,
            status_code=status,
            kind=kind_for_status(status, text).value,
            retry_after=parse_retry_after(response.headers.get("Retry-After")),
        )

    @staticmethod
    def _decode_json(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(f"Провайдер вернул не-JSON ответ: {response.text[:300]}") from exc
        if not isinstance(data, dict):
            raise ProviderError(f"Провайдер вернул не-JSON объект: {str(data)[:300]}")
        return data

    @staticmethod
    def _error_text(response: httpx.Response) -> str:
        """Human-readable description of an HTTP error (no excessive dumps)."""
        detail = ""
        try:
            data = response.json()
            if isinstance(data, dict):
                error = data.get("error")
                detail = error.get("message", "") if isinstance(error, dict) else str(error)
                if not detail:
                    detail = json.dumps(data, ensure_ascii=False)
        except ValueError:
            detail = response.text
        return f"Провайдер вернул HTTP {response.status_code}: {str(detail)[:300]}"


class StreamAggregator:
    """Assembles a response from an SSE chat.completions stream.

    `feed_line` returns the text delta carried by the line (for live display),
    `finish` — the final message, usage and finish_reason. The usage block
    arrives in the last chunk with an empty choices list
    (stream_options.include_usage).
    """

    def __init__(self, on_reasoning: Callable[[str], None] | None = None) -> None:
        self._content_parts: list[str] = []
        self._reasoning_parts: list[str] = []
        self._on_reasoning = on_reasoning
        self._tool_slots: dict[int, dict[str, str]] = {}
        self._finish_reason: str | None = None
        self._usage: dict[str, Any] | None = None
        self._done = False

    def feed_line(self, line: str) -> str:
        line = line.strip()
        if not line.startswith("data:"):
            return ""
        data = line[len("data:") :].strip()
        if data == "[DONE]":
            self._done = True
            return ""
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            return ""
        if not isinstance(chunk, dict):
            return ""
        if chunk.get("usage"):
            self._usage = chunk["usage"]
        text_delta = ""
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                self._finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            # Поток размышлений (DeepSeek reasoning_content): живой канал для UI,
            # в финальное сообщение не попадает.
            reasoning_piece = delta.get("reasoning_content")
            if isinstance(reasoning_piece, str) and reasoning_piece:
                self._reasoning_parts.append(reasoning_piece)
                if self._on_reasoning is not None:
                    self._on_reasoning(reasoning_piece)
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                self._content_parts.append(piece)
                text_delta = piece
            for raw_call in delta.get("tool_calls") or []:
                self._feed_tool_call(raw_call)
        return text_delta

    def _feed_tool_call(self, raw_call: dict[str, Any]) -> None:
        index = raw_call.get("index", 0)
        slot = self._tool_slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if raw_call.get("id"):
            slot["id"] = str(raw_call["id"])
        function = raw_call.get("function") or {}
        if function.get("name"):
            slot["name"] = str(function["name"])
        if function.get("arguments"):
            slot["arguments"] += str(function["arguments"])

    def finish(self) -> ProviderResponse:
        content = "".join(self._content_parts) or None
        tool_calls = []
        for index in sorted(self._tool_slots):
            slot = self._tool_slots[index]
            raw = {
                "id": slot["id"] or f"call_{index}",
                "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
            }
            tool_calls.append(parse_tool_call(raw))
        message = ChatMessage(
            role="assistant",
            content=content,
            tool_calls=tool_calls or None,
        )
        usage: Usage = parse_usage(self._usage)
        return ProviderResponse(
            message=message, usage=usage, finish_reason=self._finish_reason
        )
