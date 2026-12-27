"""OpenAI-compatible provider built on httpx.

Works with any endpoint speaking the chat.completions format: Yandex AI
Studio, GigaChat, DeepSeek, Ollama, etc. Supports tool calls (tools /
tool_calls), plain and streaming modes, token-usage parsing from both,
and a single retry on network or server failures.

A stream is kept alive on three budgets, all in one request: the first
fragment may take long (a reasoning model thinks before it writes —
`first_token_seconds`), after that a silence longer than
`timeout_seconds` is a stall, and no stream outlives
`stream_max_seconds`. A stream that already showed part of the answer is
never restarted — it ends as a stall carrying what did arrive.
"""

from __future__ import annotations

import json
import queue
import socket
import threading
import time
from collections.abc import Callable, Iterator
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
from reeve.providers.errors import (
    ErrorKind,
    kind_for_status,
    parse_rate_limit_reset,
    parse_retry_after,
    wait_seconds,
)

# Statuses where retrying the request once makes sense.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# Cost-aware retry: when the payload is already this large, the second
# attempt on a dying endpoint costs real money for little hope — fail
# immediately and let the fallback chain decide instead.
_COST_AWARE_RETRY_BYTES = 262_144
# Liveness budgets (mirror the ProviderConfig defaults): the first
# fragment may take minutes — a reasoning model writes nothing while it
# thinks; one hour bounds a stream that trickles forever.
DEFAULT_FIRST_TOKEN_SECONDS = 300.0
DEFAULT_STREAM_MAX_SECONDS = 3600.0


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
        first_token_seconds: float = DEFAULT_FIRST_TOKEN_SECONDS,
        stream_max_seconds: float = DEFAULT_STREAM_MAX_SECONDS,
        retry_delay_seconds: float = 1.5,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._provider_name = provider_name
        self._retry_delay = retry_delay_seconds
        self._timeout_seconds = max(float(timeout_seconds), 0.001)
        # Never shorter than the silence allowed mid-answer: a first
        # fragment that takes long is normal, a late one is not a stall.
        self._first_token_seconds = max(float(first_token_seconds), self._timeout_seconds)
        self._stream_max_seconds = max(float(stream_max_seconds), 0.0)  # 0 — unbounded
        # The provider's own rate-limit accounting, refreshed from the
        # response headers of every call (None when it sends none).
        self.last_rate_limit: dict[str, dict[str, float]] | None = None
        self._client = httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            # The socket waits for the first fragment as long as the
            # first-token budget says (plain requests too: a reasoning
            # model holds the whole answer until it is done thinking);
            # what comes after is bounded by the stream reader.
            timeout=httpx.Timeout(self._timeout_seconds, read=self._first_token_seconds),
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
                    self._capture_rate_limit(response.headers)
                    for text_delta in self._live_stream(response, aggregator):
                        if text_delta and on_delta is not None:
                            on_delta(text_delta)
            except httpx.TransportError as exc:
                if attempt == 0 and not aggregator.started:
                    # Nothing was shown yet: one more try costs time only.
                    attempt += 1
                    time.sleep(self._retry_delay)
                    continue
                if aggregator.started:
                    # Part of the answer is already on the owner's screen:
                    # a restart would show it twice.
                    raise self._stalled(
                        aggregator,
                        f"Связь с провайдером оборвалась посреди ответа ({exc.__class__.__name__}).",
                    ) from exc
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

    def _live_stream(
        self,
        response: httpx.Response,
        aggregator: StreamAggregator,
    ) -> Iterator[str]:
        """Text deltas of the stream, each waited for only as long as it may take.

        A helper thread reads the lines; this side only waits on a queue,
        so three budgets hold in one request. Before the first fragment
        the wait is `first_token_seconds` (a reasoning model may think for
        minutes). After it, `timeout_seconds` of silence is a stall — and
        lines that carry nothing (a proxy's keep-alives) are not life. The
        whole stream is bounded by `stream_max_seconds`. A budget that
        runs out ends the stream as a stall carrying what did arrive.
        """
        lines: queue.Queue[tuple[str, Any]] = queue.Queue()

        def pump() -> None:
            try:
                for item in response.iter_lines():
                    lines.put(("line", item))
                lines.put(("end", None))
            except BaseException as exc:  # noqa: BLE001 — relayed to the waiting side
                lines.put(("error", exc))

        threading.Thread(target=pump, name="reeve-stream-reader", daemon=True).start()
        started = time.monotonic()
        last_progress = started
        while True:
            now = time.monotonic()
            if aggregator.started:
                deadline = last_progress + self._timeout_seconds
            else:
                deadline = started + self._first_token_seconds
            if self._stream_max_seconds:
                deadline = min(deadline, started + self._stream_max_seconds)
            try:
                kind, item = lines.get(timeout=max(deadline - now, 0.0))
            except queue.Empty:
                self._release(response)
                if self._stream_max_seconds and time.monotonic() - started >= self._stream_max_seconds:
                    raise self._stalled(
                        aggregator,
                        f"Поток ответа шёл дольше {int(self._stream_max_seconds)} с и остановлен.",
                    )
                if not aggregator.started:
                    # Nothing was shown: the caller may try once more.
                    raise ProviderError(
                        f"Провайдер не прислал ни одного фрагмента ответа "
                        f"за {int(self._first_token_seconds)} с.",
                        kind="network",
                        retryable=True,
                    )
                raise self._stalled(
                    aggregator,
                    f"Поток ответа остановился: {int(self._timeout_seconds)} с без новых фрагментов.",
                )
            if kind == "error":
                raise item
            if kind == "end":
                return
            before = aggregator.progresses
            text_delta = aggregator.feed_line(item)
            if aggregator.progresses != before:
                last_progress = time.monotonic()  # only a line that carried something
            yield text_delta

    @staticmethod
    def _stalled(aggregator: StreamAggregator, message: str) -> ProviderError:
        """A stream that stopped after it started: never re-sent, the part that
        arrived travels with the error."""
        partial = aggregator.finish()
        received = len((partial.message.content or "").strip())
        tail = f" Успело прийти {received} знаков ответа." if received else " Текст ответа не успел начаться."
        return ProviderError(message + tail, kind=ErrorKind.STALLED.value, partial=partial)

    @staticmethod
    def _release(response: httpx.Response) -> None:
        """Let the reader thread go: a real socket is shut down under it (a
        blocked read returns at once), a memory stream is closed. Best
        effort — a reader that outlives its wait is a daemon and ends with
        the socket timeout of its own."""
        try:
            stream = response.extensions.get("network_stream")
            sock = stream.get_extra_info("socket") if stream is not None else None
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
            else:
                response.close()
        except Exception:  # noqa: BLE001 — nothing depends on this succeeding
            pass

    # ------------------------------------------------------------- helpers

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        """POST /chat/completions with a single retry on network or server failure.

        The retry honors the server's Retry-After (capped; a longer hint
        fails immediately so the caller can rotate), falls back to the
        rate-limit window's own reset header, then to a jittered backoff,
        and is skipped altogether for oversized payloads (cost-aware: a
        second huge request on a dying endpoint is waste).
        """
        attempt = 0
        payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        while True:
            try:
                response = self._client.post("/chat/completions", json=payload)
            except httpx.TransportError as exc:
                if attempt == 0:
                    attempt += 1
                    time.sleep(self._retry_delay)
                    continue
                raise ProviderError(f"Сеть недоступна: {exc}", kind="network") from exc
            self._capture_rate_limit(response.headers)
            if response.status_code in _RETRYABLE_STATUSES and attempt == 0 and payload_bytes <= _COST_AWARE_RETRY_BYTES:
                attempt += 1
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                if retry_after is None:
                    retry_after = parse_rate_limit_reset(
                        response.headers.get("x-ratelimit-reset-requests")
                        or response.headers.get("x-ratelimit-reset")
                    )
                delay = wait_seconds(attempt, retry_after)
                if delay is None:  # hint longer than the cap — rotate instead
                    raise self._http_error(response)
                time.sleep(delay)
                continue
            if response.status_code >= 400:
                raise self._http_error(response)
            return response

    def _capture_rate_limit(self, headers: Any) -> None:
        """Remember the rate-limit windows the response reports (or forget: None).

        OpenAI-style: x-ratelimit-{limit,remaining,reset}-requests[-unified];
        OpenRouter-style generic: x-ratelimit-{limit,remaining,reset} (that is
        the requests window). A tokens window is captured only when the
        provider names it specifically.
        """
        buckets: dict[str, dict[str, float]] = {}
        for bucket in ("requests", "tokens"):
            limit_header = headers.get(f"x-ratelimit-limit-{bucket}")
            if limit_header is None and bucket == "requests":
                limit_header = headers.get("x-ratelimit-limit")  # the generic window
            if limit_header is None:
                continue
            remaining_header = headers.get(
                f"x-ratelimit-remaining-{bucket}"
            ) or headers.get("x-ratelimit-remaining")
            reset_header = (
                headers.get(f"x-ratelimit-reset-{bucket}")
                or headers.get("x-ratelimit-reset")
            )
            try:
                limit = int(float(limit_header))
                remaining = int(float(remaining_header)) if remaining_header is not None else limit
            except (TypeError, ValueError):
                continue
            buckets[bucket] = {
                "limit": limit,
                "remaining": remaining,
                "reset_seconds": parse_rate_limit_reset(reset_header) or 0.0,
            }
        self.last_rate_limit = buckets or None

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
        # Fragments that carried something (text, a thought, a tool call
        # piece) — the stream has started answering once this is non-zero.
        self.progresses = 0

    @property
    def started(self) -> bool:
        """Has anything of the answer arrived yet?"""
        return self.progresses > 0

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
                self.progresses += 1
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                self._content_parts.append(piece)
                text_delta = piece
                self.progresses += 1
            raw_calls = delta.get("tool_calls") or []
            for raw_call in raw_calls:
                self._feed_tool_call(raw_call)
            if raw_calls:
                self.progresses += 1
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
