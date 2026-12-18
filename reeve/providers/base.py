"""Общие типы провайдера: сообщения, вызовы инструментов, учёт токенов.

Сообщения повторяют формат OpenAI chat.completions — это общий знаменатель
всех целевых провайдеров (Яндекс AI Studio, GigaChat, DeepSeek, Ollama).
"""

from __future__ import annotations

import json
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class ProviderError(Exception):
    """Ошибка обращения к провайдеру (после единственного повтора)."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        # Повтор возможен только для «мягких» статусов (429/5xx) в потоке.
        self.retryable = retryable


class ToolCallData(BaseModel):
    """Просьба модели вызвать инструмент."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # False, если модель вернула некорректный JSON аргументов —
    # реестр вернёт модели ошибку вместо запуска инструмента.
    arguments_ok: bool = True


class ChatMessage(BaseModel):
    """Одно сообщение диалога в терминах провайдера."""

    role: str  # system | user | assistant | tool
    content: str | None = None
    tool_calls: list[ToolCallData] | None = None
    tool_call_id: str | None = None
    name: str | None = None

    def to_wire(self) -> dict[str, Any]:
        """Формат для тела запроса chat.completions."""
        message: dict[str, Any] = {"role": self.role}
        if self.role == "assistant" and self.tool_calls:
            message["content"] = self.content  # может быть None — это допустимо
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
        else:
            message["content"] = self.content if self.content is not None else ""
        if self.role == "tool" and self.tool_call_id:
            message["tool_call_id"] = self.tool_call_id
        return message

    @classmethod
    def from_completion(cls, message: dict[str, Any]) -> "ChatMessage":
        """Разбор поля choices[0].message из ответа провайдера."""
        content = message.get("content")
        if isinstance(content, list):
            # Некоторые провайдеры присылают список частей; берём текстовые.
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
    """Разбор одного элемента tool_calls (аргументы приходят JSON-строкой)."""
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
    """Расход токенов одного обращения к модели.

    Report field names follow a stable validation-report format.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    # Присылал ли сервер блок usage вообще; иначе числа нулевые.
    reported: bool = False

    def add(self, other: "Usage") -> None:
        """Накопить расход за ход (optional-поля складываются, если оба известны)."""
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.total_tokens += other.total_tokens
        for field in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
            mine = getattr(self, field)
            theirs = getattr(other, field)
            setattr(self, field, (mine or 0) + (theirs or 0) if theirs is not None else mine)
        self.reported = self.reported or other.reported


def parse_usage(usage: dict[str, Any] | None) -> Usage:
    """Разбор блока usage из ответа или потока провайдера."""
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
    """Итог одного обращения к модели."""

    message: ChatMessage
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str | None = None


@runtime_checkable
class ProviderClient(Protocol):
    """Часть провайдера, на которую опирается цикл агента.
    Тесты подставляют фейковую реализацию с тем же интерфейсом."""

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
    ) -> ProviderResponse: ...
