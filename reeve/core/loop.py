"""The agent loop: request → model → guard → tools → answer.

One class for every entry point (CLI chat, run -z, later Telegram and
the local server): the differences are only the guard mode and the way
things are displayed. Every model action passes the guard; a refused one
does not break the turn — it is returned to the model with an explanation.
The provider itself does a single retry on failure.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from reeve.approval import ApprovalGate
from reeve.core.context import CompressionOutcome, CompressionPolicy
from reeve.core.hooks import HookRunner
from reeve.core.prune import PrunePolicy, prune_transcript
from reeve.core.todos import TodoList
from reeve.providers.base import (
    ChatMessage,
    ProviderClient,
    ProviderError,
    ToolCallData,
    Usage,
)
from reeve.storage import Storage, ToolEventRecord, TurnRecord, append_spill
from reeve.tools.registry import ToolRegistry, action_class

DEFAULT_ITERATIONS_LIMIT = 12

# Reasons a turn ends.
EXIT_FINAL_TEXT = "final_text"
EXIT_ITERATIONS_LIMIT = "iterations_limit"
EXIT_PROVIDER_ERROR = "provider_error"
EXIT_EMPTY_RESPONSE = "empty_response"
EXIT_HOOK_VETO = "hook_veto"
EXIT_INTERRUPTED = "interrupted"

# Steering (idea borrowed from a bigger engine): guidance lands where the
# model reads it — in the tool result — and the iteration budget is the
# backstop. No extra messages, no extra machinery.
_DENIAL_STREAK_LIMIT = 2
_DENIAL_BREAKER = (
    "Внимание: это уже второй отказ подряд. Не пытайтесь обойти страж другим "
    "инструментом или обходным путём — каждое действие проходит одну и ту же "
    "проверку. Измените подход: продолжите без этого действия, попросите "
    "владельца повторить запрос в диалоговом режиме (reeve chat) или завершите "
    "задание тем, что уже сделано."
)
_REPEAT_STEER = (
    "Предупреждение: это точный повтор предыдущего вызова с теми же аргументами — "
    "результат будет тем же. Используйте уже полученные данные или измените "
    "аргументы и подход."
)

# Periodic memory nudge (idea from a bigger engine): every N turns the model
# gets a one-line reminder to store durable facts. Transcript-only — the
# audit trail in storage stays clean, and the reminder rides along with the
# dialog until compression or the session end drops it.
_MEMORY_NUDGE_MARKER = "[Напоминание о долгой памяти]"
_MEMORY_NUDGE_TEXT = (
    f"{_MEMORY_NUDGE_MARKER} Сверьте разговор с долгой памятью: если появились "
    "стойкие факты (решения, предпочтения владельца, состояние проекта) — сохраните "
    "их через memory_write (file='memory' или 'user'). Разовые детали задачи "
    "записывать не нужно; если сохранять нечего, ничего не делайте."
)

# Callback for entry points: (tool_name, arguments, status, short result).
ToolEventCallback = Callable[[str, dict[str, Any], str, str], None]

_STATUS_ERROR = "error"
_STATUS_DENIED = "denied"
_STATUS_EXECUTED = "executed"


@dataclass
class LoopResult:
    """The outcome of a single agent turn."""

    final_text: str
    completed: bool
    exit_reason: str
    usage: Usage = field(default_factory=Usage)
    api_calls: int = 0
    iterations: int = 0
    seconds: float = 0.0
    session_id: str = ""
    error: str | None = None
    # (input, output) USD per 1M tokens — set by the loop from config.
    price_per_mtokens: tuple[float, float] | None = None

    @property
    def report(self) -> dict[str, Any]:
        """Run-report fields (stable validation-report format)."""
        cost, status = self._estimate_cost()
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
                "estimated_cost_usd": cost,
                "cost_status": status,
                "completed": self.completed,
                "turn_exit_reason": self.exit_reason,
                "seconds": round(self.seconds, 3),
            },
        }

    def _estimate_cost(self) -> tuple[float | None, str]:
        """USD estimate from configured per-million prices, when both are set."""
        if self.price_per_mtokens is None:
            return None, "unknown"
        price_in, price_out = self.price_per_mtokens
        cost = (
            self.usage.input_tokens * price_in + self.usage.output_tokens * price_out
        ) / 1_000_000
        return round(cost, 6), "estimated"

    # Filled in by the loop after the turn (not serialized into the report).
    _model: str = ""
    _provider: str = ""


class AgentLoop:
    """One loop for chat / run / future entry points.

    The transcript is kept in memory and written to SQLite in parallel;
    several `run()` calls in a row continue the same session (chat mode).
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
        context_policy: CompressionPolicy | None = None,
        compression_provider: ProviderClient | None = None,
        price_per_mtokens: tuple[float, float] | None = None,
        todo_list: TodoList | None = None,
        memory_nudge_interval: int = 0,
        child_sink: dict | None = None,
        kernel_box: dict | None = None,
        prune_policy: PrunePolicy | None = None,
        hooks: HookRunner | None = None,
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
        self._context_policy = context_policy
        # Optional cheaper provider for compression/summarization; its spend
        # is attributed to the same turn's usage and api_calls.
        self._compression_provider = compression_provider
        self._price_per_mtokens = price_per_mtokens  # (input, output), USD per 1M
        self._todo_list = todo_list
        # 0 disables the periodic "save durable facts" reminder.
        self._memory_nudge_interval = max(int(memory_nudge_interval), 0)
        self._turn_count = 0
        self._transcript: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
        self._session_id: str | None = None
        # True when SQLite refused to create the session — every further
        # record goes to the spill file instead of the database.
        self._session_lost = False
        # Shared sink for delegated subagents' spend (delegate_task):
        # {"usage": Usage | None, "calls": int}. Folded into the turn in run().
        self._child_sink = child_sink
        # Deterministic pre-turn trimming (None = feature off).
        self._prune_policy = prune_policy
        # Cooperative interrupt (the owner pressed «Стоп»): checked between
        # iterations; a running tool call finishes, then the turn ends.
        self._interrupt_requested = False
        # Per-iteration text segments (reference-core style interleaved feed): the
        # model's text between tool-call groups, with monotonic offsets so
        # the renderer can interleave them with tool events.
        self.text_parts: list[dict[str, Any]] = []
        self._turn_started = 0.0
        # Owner's shell hooks around the turn (None = none configured).
        self._hooks = hooks
        # execute_code kernel box: {"kernel": ToolKernel | None, "session": id}.
        self._kernel_box = kernel_box

    # --------------------------------------------------------------- public

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def todos(self) -> TodoList | None:
        return self._todo_list

    @property
    def provider(self) -> ProviderClient:
        """The current provider — read for reports and model menus."""
        return self._provider

    def request_interrupt(self) -> None:
        """Ask the running turn to stop at the next iteration boundary."""
        self._interrupt_requested = True

    def close(self) -> None:
        """Release long-lived resources (the execute_code kernel)."""
        if self._kernel_box is not None and self._kernel_box.get("kernel") is not None:
            try:
                self._kernel_box["kernel"].close()
            except Exception:  # noqa: BLE001 — closing must never raise
                pass
            self._kernel_box["kernel"] = None

    def set_provider(self, provider: ProviderClient) -> None:
        """Swap the model mid-dialog: the transcript and session stay."""
        self._provider = provider

    def restore(self, transcript: list[ChatMessage], session_id: str) -> None:
        """Continue an existing session (a fork): adopt its transcript and id.

        The transcript comes from storage, first message is the system one;
        run() will not re-create the session or re-persist the prompt.
        """
        if not transcript or transcript[0].role != "system":
            raise ValueError("Транскрипт должен начинаться с системного сообщения")
        self._transcript = list(transcript)
        self._session_id = session_id

    def run(
        self,
        user_text: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
        stream: bool = False,
    ) -> LoopResult:
        """One turn: the owner's message → the loop → the final text."""
        if self._session_id is None:
            try:
                self._session_id = self._storage.create_session(
                    mode=self._gate.mode.value,
                    workdir=str(self._workdir),
                    model=self._provider.model,
                    provider=self._provider.provider_name,
                )
                # The system prompt lands in storage for auditing.
                self._storage.add_message(self._session_id, self._transcript[0])
            except sqlite3.DatabaseError:
                # No session record → the whole turn spills to JSONL; keep going.
                append_spill(
                    self._storage.spill_path,
                    {"kind": "session_create", "mode": self._gate.mode.value,
                     "model": self._provider.model, "user_text": user_text[:2000]},
                )
                self._session_id = None
                self._session_lost = True
        started = time.monotonic()
        self._turn_started = started
        self.text_parts = []
        # The execute_code kernel needs the session id for its audit trail.
        if self._kernel_box is not None:
            self._kernel_box["session"] = self._session_id
        # pre_llm_call hooks run once per turn, before any model call:
        # they may veto the turn outright or append context to the message.
        effective_text = user_text
        if self._hooks is not None and self._hooks.has_pre_llm():
            outcome = self._hooks.run_pre_llm(
                user_message=user_text,
                session_id=self._session_id,
                model=self._provider.model,
                platform="loop",
            )
            if outcome.blocked:
                result = LoopResult(
                    final_text=f"Ход остановлен хуком: {outcome.message}",
                    completed=False,
                    exit_reason=EXIT_HOOK_VETO,
                    error=outcome.message,
                )
                return self._finish_turn(result, started)
            if outcome.context:
                effective_text = f"{user_text}\n\n[Контекст от хука pre_llm_call]:\n{outcome.context}"
        self._append(ChatMessage(role="user", content=effective_text))
        self._prune_before_turn()

        result = self._cycle(on_delta=on_delta, on_reasoning=on_reasoning, stream=stream)
        self._compress_if_needed(result)
        # Delegated subagents' spend belongs to this turn's report — fold
        # it in before the TurnRecord lands, then reset the sink.
        if self._child_sink is not None and self._child_sink.get("usage") is not None:
            result.usage.add(self._child_sink["usage"])
            result.api_calls += int(self._child_sink.get("calls", 0))
            self._child_sink["usage"] = None
            self._child_sink["calls"] = 0
        self._turn_count += 1
        if (
            self._memory_nudge_interval
            and result.completed
            and self._turn_count % self._memory_nudge_interval == 0
        ):
            # Transcript-only reminder; storage keeps the clean audit trail.
            self._transcript.append(ChatMessage(role="system", content=_MEMORY_NUDGE_TEXT))
        return self._finish_turn(result, started)

    def _finish_turn(self, result: LoopResult, started: float) -> LoopResult:
        """Stamp timing/model/prices and persist the TurnRecord (spill-safe)."""
        result.seconds = time.monotonic() - started
        result.session_id = self._session_id
        result._model = self._provider.model
        result._provider = self._provider.provider_name
        result.price_per_mtokens = self._price_per_mtokens

        turn = TurnRecord(
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            total_tokens=result.usage.total_tokens,
            api_calls=result.api_calls,
            completed=result.completed,
            exit_reason=result.exit_reason,
            seconds=result.seconds,
        )
        if self._session_id is not None:
            self._persist(
                {"kind": "turn", "session_id": self._session_id, "turn": turn.__dict__},
                lambda: self._storage.add_turn(self._session_id, turn),
            )
        elif self._session_lost:
            append_spill(self._storage.spill_path, {"kind": "turn", "turn": turn.__dict__})
        return result

    # -------------------------------------------------------------- internal

    def _prune_before_turn(self) -> None:
        """Deterministic pre-turn trimming of the live transcript (no LLM).

        The audit trail in storage keeps the full history; originals of
        pruned tool results are archived next to the database. Runs before
        any tool of the current turn executes, so the current turn's
        results are safe by construction.
        """
        if self._prune_policy is None:
            return
        pruned = prune_transcript(
            self._transcript,
            self._prune_policy,
            self._storage.path.parent / "pruned",
        )
        if pruned is not None:
            self._transcript = pruned

    def _persist(self, record: dict[str, Any], write: Callable[[], Any]) -> None:
        """One storage write, honestly survivable.

        A locked, corrupted or replaced database file must not kill the
        turn: the record lands in a JSONL spill next to the database
        (session rescue) and the dialog goes on. The in-memory transcript
        is unaffected either way.
        """
        try:
            write()
        except sqlite3.DatabaseError:
            append_spill(self._storage.spill_path, record)

    def _compress_if_needed(self, result: LoopResult) -> None:
        """Squeeze the transcript back into budget after a turn.

        Compression prefers the auxiliary (cheaper) provider when one is
        configured; if the cheap lane fails, the main provider serves once —
        a failed compression is skipped silently otherwise, and the next
        turn retries. The summarizer call is accounted for in usage and
        api_calls either way.
        """
        if self._context_policy is None or self._session_id is None:
            return
        cheap = self._compression_provider
        try:
            outcome: CompressionOutcome | None = self._context_policy.maybe_compress(
                self._transcript, cheap or self._provider
            )
        except ProviderError:
            if cheap is None:
                return
            try:
                outcome = self._context_policy.maybe_compress(self._transcript, self._provider)
            except ProviderError:
                return
        if outcome is None:
            return
        self._transcript = outcome.transcript
        result.usage.add(outcome.usage)
        result.api_calls += outcome.calls
        # The summary lands in storage too — the live transcript is compressed,
        # the audit trail is not.
        self._persist(
            {"kind": "message", "session_id": self._session_id,
             "message": outcome.summary_message.model_dump(mode="json")},
            lambda: self._storage.add_message(self._session_id, outcome.summary_message),
        )
        # A non-empty todo plan rides right after the summary, so a long task
        # survives squeezing; transcript-only, the audit trail stays clean.
        if self._todo_list is not None and not self._todo_list.is_empty():
            self._transcript.append(self._todo_list.as_message())

    def _append(self, message: ChatMessage) -> None:
        self._transcript.append(message)
        if self._session_id is not None:
            self._persist(
                {"kind": "message", "session_id": self._session_id,
                 "message": message.model_dump(mode="json")},
                lambda: self._storage.add_message(self._session_id, message),
            )
        elif self._session_lost:
            append_spill(
                self._storage.spill_path, {"kind": "message", "message": message.model_dump(mode="json")}
            )

    def _cycle(self, *, on_delta: Callable[[str], None] | None, on_reasoning: Callable[[str], None] | None, stream: bool) -> LoopResult:
        result = LoopResult(final_text="", completed=False, exit_reason=EXIT_PROVIDER_ERROR)
        # Per-turn steering state: consecutive guard denials and the signature
        # of the last executed call (for repeat detection).
        self._denial_streak = 0
        self._last_call_key: tuple[str, str] | None = None
        # Empty-response guard: one silent retry, then an honest failure.
        self._empty_retried = False
        tools = self._registry.wire_schemas(self._enabled) or None
        for _ in range(self._limit):
            if self._interrupt_requested:
                result.final_text = "Ход остановлен владельцем."
                result.completed = False
                result.exit_reason = EXIT_INTERRUPTED
                result.error = "прервано владельцем"
                return result
            try:
                response = self._provider.complete(
                    self._transcript, tools, stream=stream, on_delta=on_delta,
                    on_reasoning=on_reasoning,
                )
            except ProviderError as exc:
                result.exit_reason = EXIT_PROVIDER_ERROR
                result.error = str(exc)
                return result
            result.api_calls += 1
            result.iterations += 1
            result.usage.add(response.usage)
            self._append(response.message)
            segment = (response.message.content or "").strip()
            if segment:
                self.text_parts.append(
                    {"at": round(time.monotonic() - self._turn_started, 1), "text": segment}
                )

            calls = response.message.tool_calls or []
            if not calls:
                content = response.message.content or ""
                if not content.strip():
                    if self._empty_retried:
                        result.final_text = ""
                        result.completed = False
                        result.exit_reason = EXIT_EMPTY_RESPONSE
                        result.error = "модель дважды подряд вернула пустой ответ"
                        return result
                    self._empty_retried = True
                    # Retry without the empty assistant message in the live
                    # transcript; the audit record in storage stays as is.
                    self._transcript.pop()
                    continue
                result.final_text = content
                result.completed = True
                result.exit_reason = EXIT_FINAL_TEXT
                return result
            for call in calls:
                self._execute_call(call)
        result.final_text = response.message.content or ""
        result.exit_reason = EXIT_ITERATIONS_LIMIT
        return result

    def _execute_call(self, call: ToolCallData) -> None:
        """Hooks → guard → execution → result (or the refusal) back to the model."""
        status = _STATUS_EXECUTED
        executed_at = time.monotonic()
        if not call.arguments_ok:
            result_text = (
                f"Ошибка: модель вернула некорректный JSON в аргументах для «{call.name}». "
                "Повторите вызов с корректным JSON-объектом."
            )
            status = _STATUS_ERROR
            arguments: dict[str, Any] = {}
        else:
            # pre_tool_call hooks see and may veto/reshape the call BEFORE
            # the guard; the gate then evaluates the (possibly modified) args.
            hook_args: dict[str, Any] | None = None
            if self._hooks is not None and self._hooks.has_pre_tool():
                hook_out = self._hooks.run_pre_tool(
                    tool_name=call.name, args=call.arguments, session_id=self._session_id
                )
                if hook_out.blocked:
                    result_text = hook_out.message or "Действие заблокировано хуком."
                    status = _STATUS_DENIED
                    arguments = call.arguments
                    self._append_tool_result(call, result_text, status, arguments, executed_at)
                    return
                hook_args = hook_out.args
            if hook_args is not None:
                call.arguments = hook_args
            tool = self._registry.get(call.name)
            need = tool.approval(call.arguments, self._workdir) if tool else None
            verdict = self._gate.check(need)
            if verdict.allowed:
                call_key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
                result_text = self._registry.execute(call.name, call.arguments, self._workdir)
                if result_text.startswith("Ошибка"):
                    status = _STATUS_ERROR
                else:
                    self._denial_streak = 0
                    if call_key == self._last_call_key:
                        result_text += f"\n\n{_REPEAT_STEER}"
                self._last_call_key = call_key
                if self._hooks is not None:
                    self._hooks.run_post_tool(
                        tool_name=call.name,
                        args=call.arguments,
                        result=result_text,
                        duration_ms=int((time.monotonic() - executed_at) * 1000),
                        session_id=self._session_id,
                    )
            else:
                self._denial_streak += 1
                status = _STATUS_DENIED
                result_text = verdict.explanation or "Действие отклонено стражем."
                if self._denial_streak >= _DENIAL_STREAK_LIMIT:
                    result_text += f"\n\n{_DENIAL_BREAKER}"
                self._last_call_key = None
            arguments = call.arguments
        self._append_tool_result(call, result_text, status, arguments, executed_at)

    def _append_tool_result(
        self,
        call: ToolCallData,
        result_text: str,
        status: str,
        arguments: dict[str, Any],
        executed_at: float,
    ) -> None:
        duration_ms = int((time.monotonic() - executed_at) * 1000)
        output_bytes = len(result_text.encode("utf-8"))
        if self._on_tool_event is not None:
            self._on_tool_event(call.name, arguments, status, result_text)
        if self._session_id is not None:
            self._persist(
                {"kind": "tool_event", "session_id": self._session_id,
                 "tool_name": call.name, "status": status, "result": result_text[:2000]},
                lambda: self._storage.add_tool_event(
                    self._session_id,
                    ToolEventRecord(
                        tool_name=call.name,
                        arguments=arguments,
                        result=result_text,
                        status=status,
                        duration_ms=duration_ms,
                        output_bytes=output_bytes,
                        action_class=action_class(call.name),
                    ),
                ),
            )
        self._append(
            ChatMessage(role="tool", content=result_text, tool_call_id=call.id)
        )
