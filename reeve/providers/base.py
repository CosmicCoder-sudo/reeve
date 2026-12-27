"""Provider-wide types: messages, tool calls, token accounting.

Messages follow the OpenAI chat.completions format — the common denominator
of all target providers (Yandex AI Studio, GigaChat, DeepSeek, Ollama).
"""

from __future__ import annotations

import json
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class ProviderError(Exception):
    """Provider request failure (after the single retry).

    `kind`/`status_code`/`retry_after` feed the error classifier
    (reeve.providers.errors); plain construction keeps working — the
    classifier treats them as "unknown". `partial` is what a stream
    managed to answer before it stopped (nothing was stored yet).
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        kind: str = "unknown",
        retry_after: float | None = None,
        partial: ProviderResponse | None = None,
    ) -> None:
        super().__init__(message)
        # A retry is only possible for "soft" statuses (429/5xx) in streams.
        self.retryable = retryable
        self.status_code = status_code
        self.kind = kind
        # Seconds, from the server's Retry-After hint when it sent one.
        self.retry_after = retry_after
        self.partial = partial


class ToolCallData(BaseModel):
    """The model's request to call a tool."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # False when the model returned invalid JSON for the arguments —
    # the registry returns an error to the model instead of running the tool.
    arguments_ok: bool = True


class ImagePart(BaseModel):
    """One image attached to a user message (base64, OpenAI data-URL style)."""

    media_type: str  # "image/png" | "image/jpeg" | "image/webp" | "image/gif"
    data: str        # base64 body, no data: prefix

    def data_url(self) -> str:
        return f"data:{self.media_type};base64,{self.data}"


class ChatMessage(BaseModel):
    """A single dialog message in provider terms."""

    role: str  # system | user | assistant | tool
    content: str | None = None
    tool_calls: list[ToolCallData] | None = None
    tool_call_id: str | None = None
    name: str | None = None
    # Images ride on user messages only; vision-capable providers get a
    # multipart content array, text-only ones get the degrade path.
    images: list[ImagePart] | None = None
    # Storage order inside the session; filled by the storage layer only.
    # Never serialized into provider requests (to_wire ignores it).
    seq: int | None = None

    def to_wire(self) -> dict[str, Any]:
        """Format for the chat.completions request body."""
        message: dict[str, Any] = {"role": self.role}
        if self.role == "assistant" and self.tool_calls:
            message["content"] = self.content  # may be None — that is allowed
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in self.tool_calls
            ]
        elif self.role == "user" and self.images:
            # Multipart content: text first, then the images as data URLs.
            parts: list[dict[str, Any]] = []
            if self.content:
                parts.append({"type": "text", "text": self.content})
            for image in self.images:
                parts.append({"type": "image_url", "image_url": {"url": image.data_url()}})
            message["content"] = parts
        else:
            message["content"] = self.content if self.content is not None else ""
        if self.role == "tool" and self.tool_call_id:
            message["tool_call_id"] = self.tool_call_id
        return message

    @classmethod
    def from_completion(cls, message: dict[str, Any]) -> "ChatMessage":
        """Parse the choices[0].message field from a provider response."""
        content = message.get("content")
        if isinstance(content, list):
            # Some providers send a list of parts; take the text ones.
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        tool_calls: list[ToolCallData] | None = None
        raw_calls = message.get("tool_calls") or []
        if raw_calls:
            tool_calls = [parse_tool_call(raw) for raw in raw_calls]
        return cls(
            role=message.get("role", "assistant"),
            content=content,
            tool_calls=tool_calls,
            tool_call_id=message.get("tool_call_id"),
            name=message.get("name"),
        )


def parse_tool_call(raw: dict[str, Any]) -> ToolCallData:
    """Parse one tool_calls element (arguments arrive as a JSON string)."""
    function = raw.get("function") or {}
    raw_arguments = function.get("arguments")
    arguments: dict[str, Any] = {}
    arguments_ok = True
    if isinstance(raw_arguments, dict):
        arguments = raw_arguments
    elif isinstance(raw_arguments, str):
        try:
            parsed = json.loads(raw_arguments)
            if isinstance(parsed, dict):
                arguments = parsed
        except json.JSONDecodeError:
            arguments_ok = False
    return ToolCallData(
        id=raw.get("id") or "",
        name=function.get("name") or "",
        arguments=arguments,
        arguments_ok=arguments_ok,
    )


class Usage(BaseModel):
    """Token usage of a single model call.

    Report field names follow a stable validation-report format.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    # Whether the server sent a usage block at all; otherwise the numbers are zero.
    reported: bool = False

    def add(self, other: "Usage") -> None:
        """Accumulate usage for a turn (optional fields are summed when both are known)."""
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.total_tokens += other.total_tokens
        for field in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
            mine = getattr(self, field)
            theirs = getattr(other, field)
            setattr(self, field, (mine or 0) + (theirs or 0) if theirs is not None else mine)
        self.reported = self.reported or other.reported


def parse_usage(usage: dict[str, Any] | None) -> Usage:
    """Parse the usage block from a provider response or stream."""
    if not usage:
        return Usage()
    input_tokens = usage.get("prompt_tokens") or 0
    output_tokens = usage.get("completion_tokens") or 0
    total = usage.get("total_tokens")
    if total is None:
        total = input_tokens + output_tokens
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    cache_read = prompt_details.get("cached_tokens")
    if cache_read is None:
        cache_read = usage.get("cache_read_input_tokens")
    cache_write = usage.get("cache_creation_input_tokens")
    reasoning = completion_details.get("reasoning_tokens")
    if reasoning is None:
        reasoning = usage.get("reasoning_tokens")
    return Usage(
        input_tokens=int(input_tokens),
        output_tokens=int(output_tokens),
        total_tokens=int(total),
        cache_read_tokens=int(cache_read) if cache_read is not None else None,
        cache_write_tokens=int(cache_write) if cache_write is not None else None,
        reasoning_tokens=int(reasoning) if reasoning is not None else None,
        reported=True,
    )


class ProviderResponse(BaseModel):
    """The result of a single model call."""

    message: ChatMessage
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str | None = None


@runtime_checkable
class ProviderClient(Protocol):
    """The provider surface the agent loop relies on.
    Tests substitute a fake implementation with the same interface."""

    @property
    def model(self) -> str: ...

    @property
    def provider_name(self) -> str: ...

    def complete(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        on_delta: Any = None,
        on_reasoning: Any = None,
    ) -> ProviderResponse: ...
