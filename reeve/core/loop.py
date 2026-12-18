"""Цикл агента: запрос → модель → страж → инструменты → ответ.

Один класс для всех точек входа (CLI chat, run -z, позже Telegram и
сервер): различия — только в режиме стража и способе показа. Каждое
действие модели проходит страж; запрещённое не валит ход, а возвращается
модели с объяснением. Провайдер сам делает один повтор при сбое.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from reeve.approval import ApprovalGate
from reeve.providers.base import (
    ChatMessage,
    ProviderClient,
    ProviderError,
    ToolCallData,
    Usage,
)
from reeve.storage import Storage, ToolEventRecord, TurnRecord
from reeve.tools.registry import ToolRegistry

DEFAULT_ITERATIONS_LIMIT = 12

# Причины завершения хода.
EXIT_FINAL_TEXT = "final_text"
EXIT_ITERATIONS_LIMIT = "iterations_limit"
EXIT_PROVIDER_ERROR = "provider_error"

# Колбэк для точек входа: (tool_name, arguments, status, краткий результат).
ToolEventCallback = Callable[[str, dict[str, Any], str, str], None]

_STATUS_ERROR = "error"
_STATUS_DENIED = "denied"
_STATUS_EXECUTED = "executed"


@dataclass
class LoopResult:
    """Итог одного хода агента."""

    final_text: str
    completed: bool
    exit_reason: str
    usage: Usage = field(default_factory=Usage)
    api_calls: int = 0
    iterations: int = 0
    seconds: float = 0.0
    session_id: str = ""
    error: str | None = None

    @property
    def report(self) -> dict[str, Any]:
        """Run-report fields (stable validation-report format)."""
        return {
            "model": self._model,
            "provider": self._provider,
            **{
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
                "cache_read_tokens": self.usage.cache_read_tokens,
                "cache_write_tokens": self.usage.cache_write_tokens,
                "reasoning_tokens": self.usage.reasoning_tokens,
                "total_tokens": self.usage.total_tokens,
                "api_calls": self.api_calls,
                "estimated_cost_usd": None,
                "cost_status": "unknown",
                "completed": self.completed,
                "turn_exit_reason": self.exit_reason,
                "seconds": round(self.seconds, 3),
            },
        }

    # Заполняются циклом после хода (не сериализуются в отчёт).
    _model: str = ""
    _provider: str = ""


class AgentLoop:
    """Единый цикл для chat / run / будущих точек входа.

    Транскрипт держится в памяти и параллельно пишется в SQLite;
    несколько `run()` подряд продолжают одну сессию (режим chat).
    """

    def __init__(
        self,
        *,
        provider: ProviderClient,
        registry: ToolRegistry,
        gate: ApprovalGate,
        storage: Storage,
        system_prompt: str,
        workdir: Path,
        enabled_tools: list[str] | None = None,
        iterations_limit: int = DEFAULT_ITERATIONS_LIMIT,
        on_tool_event: ToolEventCallback | None = None,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._gate = gate
        self._storage = storage
        self._system_prompt = system_prompt
        self._workdir = workdir
        self._enabled = enabled_tools
        self._limit = iterations_limit
        self._on_tool_event = on_tool_event
        self._transcript: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
        self._session_id: str | None = None

    # ------------------------------------------------------------- публичное

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def run(
        self,
        user_text: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        stream: bool = False,
    ) -> LoopResult:
        """Один ход: сообщение владельца → цикл → финальный текст."""
        if self._session_id is None:
            self._session_id = self._storage.create_session(
                mode=self._gate.mode.value,
                workdir=str(self._workdir),
                model=self._provider.model,
                provider=self._provider.provider_name,
            )
            # Системный промпт попадает в хранилище для аудита.
            self._storage.add_message(self._session_id, self._transcript[0])
        started = time.monotonic()
        self._append(ChatMessage(role="user", content=user_text))

        result = self._cycle(on_delta=on_delta, stream=stream)
        result.seconds = time.monotonic() - started
        result.session_id = self._session_id
        result._model = self._provider.model
        result._provider = self._provider.provider_name

        self._storage.add_turn(
            self._session_id,
            TurnRecord(
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                total_tokens=result.usage.total_tokens,
                api_calls=result.api_calls,
                completed=result.completed,
                exit_reason=result.exit_reason,
                seconds=result.seconds,
            ),
        )
        return result

    # ------------------------------------------------------------- внутреннее

    def _append(self, message: ChatMessage) -> None:
        self._transcript.append(message)
        if self._session_id is not None:
            self._storage.add_message(self._session_id, message)

    def _cycle(self, *, on_delta: Callable[[str], None] | None, stream: bool) -> LoopResult:
        result = LoopResult(final_text="", completed=False, exit_reason=EXIT_PROVIDER_ERROR)
        tools = self._registry.wire_schemas(self._enabled) or None
        for _ in range(self._limit):
            try:
                response = self._provider.complete(
                    self._transcript, tools, stream=stream, on_delta=on_delta
                )
            except ProviderError as exc:
                result.exit_reason = EXIT_PROVIDER_ERROR
                result.error = str(exc)
                return result
            result.api_calls += 1
            result.iterations += 1
            result.usage.add(response.usage)
            self._append(response.message)

            calls = response.message.tool_calls or []
            if not calls:
                result.final_text = response.message.content or ""
                result.completed = True
                result.exit_reason = EXIT_FINAL_TEXT
                return result
            for call in calls:
                self._execute_call(call)
        result.final_text = response.message.content or ""
        result.exit_reason = EXIT_ITERATIONS_LIMIT
        return result

    def _execute_call(self, call: ToolCallData) -> None:
        """Страж → исполнение → результат (или объяснение) обратно модели."""
        status = _STATUS_EXECUTED
        if not call.arguments_ok:
            result_text = (
                f"Ошибка: модель вернула некорректный JSON в аргументах для «{call.name}». "
                "Повторите вызов с корректным JSON-объектом."
            )
            status = _STATUS_ERROR
            arguments: dict[str, Any] = {}
        else:
            tool = self._registry.get(call.name)
            need = tool.approval(call.arguments, self._workdir) if tool else None
            verdict = self._gate.check(need)
            if verdict.allowed:
                result_text = self._registry.execute(call.name, call.arguments, self._workdir)
                if result_text.startswith("Ошибка"):
                    status = _STATUS_ERROR
            else:
                result_text = verdict.explanation or "Действие отклонено стражем."
                status = _STATUS_DENIED
        if self._on_tool_event is not None:
            self._on_tool_event(call.name, call.arguments, status, result_text)
        if self._session_id is not None:
            self._storage.add_tool_event(
                self._session_id,
                ToolEventRecord(
                    tool_name=call.name,
                    arguments=call.arguments,
                    result=result_text,
                    status=status,
                ),
            )
        self._append(
            ChatMessage(role="tool", content=result_text, tool_call_id=call.id)
        )
