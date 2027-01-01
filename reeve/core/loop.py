"""The agent loop: request → model → guard → tools → answer.

One class for every entry point (CLI chat, run -z, later Telegram and
the local server): the differences are only the guard mode and the way
things are displayed. Every model action passes the guard; a refused one
does not break the turn — it is returned to the model with an explanation.
The provider itself does a single retry on failure.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from reeve.approval import ApprovalGate, Mode, UNATTENDED_MODES
from reeve.core.context import CompressionOutcome, CompressionPolicy
from reeve.core.estop import EXIT_ESTOP, estop_engaged
from reeve.core.lease import session_lease
from reeve.core.reasoning_tags import strip_reasoning_tags
from reeve.core.hooks import HookRunner
from reeve.core.image_eviction import (
    DEFAULT_REQUEST_IMAGE_BUDGET,
    DEFAULT_REQUEST_IMAGE_CAP,
    evict_stale_images,
)
from reeve.core.injection import EXTERNAL_CONTENT_TOOLS, scan_text, wrap_result
from reeve.core.prune import PrunePolicy, prune_transcript
from reeve.core.todos import TodoList
from reeve.providers.base import (
    ChatMessage,
    ProviderClient,
    ProviderError,
    ToolCallData,
    Usage,
)
from reeve.providers.errors import ErrorKind, classify_error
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
EXIT_SESSION_BUSY = "session_busy"
EXIT_CONTEXT_OVERSHOT = "context_overshoot"
EXIT_LENGTH_LIMIT = "length_limit"
EXIT_CONTENT_FILTER = "content_filter"

# Share of the iteration budget spent at which the turn warns once —
# the model wraps up instead of being cut mid-step without a word.
BUDGET_WARN_RATIO = 0.8

# Refused-turn exclusion (idea from a bigger engine): a safety filter
# judges the whole thread, so a refused turn must leave the model's view
# or it refuses every later message. The journal keeps everything.
_MAX_REFUSED_RECORDS = 20
_REFUSED_EXPLAINED = (
    "Провайдерский фильтр отклонил этот запрос. Этот ход больше не передаётся "
    "модели: сообщение и всё, что за ним, сохранены в журнале, но из контекста "
    "исключены. Переформулируйте просьбу — следующий ход начнётся с того места, "
    "где диалог был принят."
)
_REFUSED_PLAIN = (
    "Провайдерский фильтр отклонил этот запрос. Переформулируйте его или "
    "начните новый диалог."
)

# Output-limit recovery (idea from a bigger engine): an answer the output
# limit cut mid-sentence is continued, not delivered as if it were whole.
# Bounded — a model stuck against its limit must not loop forever.
MAX_LENGTH_CONTINUES = 2
_CONTINUE_AFTER_CUT = (
    "Продолжай ответ с того места, где он оборвался. Не начинай заново и не "
    "повторяй уже написанное — сразу допиши продолжение."
)
_CUT_NOTE = "⚠ Ответ неполный: модель достигла лимита вывода и продолжить его не смогла."
_CUT_TAIL = "\n\n…[ответ обрезан по лимиту вывода модели]"
# An answer the provider's stream stopped in the middle of (a stall, a cut
# connection): what did arrive is kept and delivered, marked both ways.
_STALL_NOTE = "⚠ Ответ неполный: связь с моделью оборвалась посреди ответа."
_STALL_TAIL = "\n\n…[ответ оборван: поток провайдера остановился]"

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
# From the third identical outcome of one call in a turn. Never a refusal:
# waiting on a background process may legitimately repeat a call — the
# steering says what is happening, the model decides.
_REPEAT_LOOP = (
    "Предупреждение: этот же вызов с теми же аргументами уже {count} раз за ход "
    "вернул тот же результат — ещё один повтор его не изменит. Измените подход "
    "или аргументы либо завершите ход и скажите владельцу прямо, что не "
    "получается и почему."
)
# The tools whose writes the checkpoint ledger remembers.
_AGENT_WRITE_TOOLS = frozenset({"write_file", "edit_file", "undo_edit"})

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

# The prefix /plan (and chat.send plan=True) puts before the task: the
# turn plans instead of acting, the owner approves, the next normal
# turn follows the plan that is already in the transcript.
PLAN_DIRECTIVE = (
    "[РЕЖИМ ПЛАНА] Составь пошаговый план решения задачи. Инструменты "
    "отключены — ничего не выполняй и не пытайся. Верни план текстом: "
    "шаги, вопросы владельцу, если что-то неясно, и чем проверить "
    "результат. Исполнение начнётся после подтверждения владельца.\n\n"
    "Задача: "
)


# Reply-language names for the per-turn directive (the row is written in
# English so the instruction is unambiguous to any model).
_LANGUAGE_NAMES = {"en": "English", "de": "German", "fr": "French", "es": "Spanish"}


class InterruptScope:
    """A registry of loops one host can stop together (a turn's subtree).

    Not a flag: a scope object with a latched reason. `request_interrupt`
    on the parent loop fans out to every loop currently tracked in the
    scope — a delegate child dies with its parent instead of outliving
    the turn that spawned it. The reverse never happens: a child's own
    interrupt (its scope registration is discarded when the child turn
    ends) does not touch the parent. A cancel LATCHES — a child that
    registers after the cancel is interrupted immediately, so a cancel
    never loses the race with a turn that has not started yet.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tracked: list[Any] = []
        self.reason: str | None = None

    def cancel(self, reason: str = "остановлено владельцем") -> int:
        """Interrupt every tracked loop; returns how many were stopped."""
        with self._lock:
            self.reason = reason
            targets = list(self._tracked)
        for loop in targets:
            try:
                loop.request_interrupt()
            except Exception:  # noqa: BLE001 — one dead loop must not block the rest
                pass
        return len(targets)

    def track(self, loop: Any):
        """Register a child loop for exactly its run duration."""
        import contextlib

        with self._lock:
            self._tracked.append(loop)
            latched = self.reason
        if latched is not None:
            # Already cancelled: interrupt at once — never start into a
            # cancelled scope.
            loop.request_interrupt()

        @contextlib.contextmanager
        def _tracked_ctx():
            try:
                yield
            finally:
                with self._lock:
                    if loop in self._tracked:
                        self._tracked.remove(loop)

        return _tracked_ctx()


@dataclass
class LoopResult:
    """The outcome of a single agent turn."""

    final_text: str
    completed: bool
    exit_reason: str
    usage: Usage = field(default_factory=Usage)
    api_calls: int = 0
    iterations: int = 0
    # Tool calls the guard let through — whether anything on disk or out
    # in the world may have changed. Zero means a re-run repeats nothing.
    tools_run: int = 0
    seconds: float = 0.0
    session_id: str = ""
    error: str | None = None
    # The provider error's kind (reeve.providers.errors.ErrorKind) when the
    # turn ended on one — the taxonomy reads it instead of guessing from text.
    error_kind: str = ""
    # (input, output) USD per 1M tokens — set by the loop from config.
    price_per_mtokens: tuple[float, float] | None = None
    # Failover notices from the fallback chain ("to: reason"), folded into
    # the report only when non-empty — the base shape stays untouched.
    failovers: list[str] = field(default_factory=list)
    # Observations that are not failures (a dropped prompt cache), folded
    # into the report the same way.
    diagnostics: list[str] = field(default_factory=list)

    @property
    def report(self) -> dict[str, Any]:
        """Run-report fields (stable validation-report format)."""
        cost, status = self._estimate_cost()
        fields: dict[str, Any] = {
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
        if self.failovers:
            fields["failovers"] = self.failovers
        if self.diagnostics:
            fields["diagnostics"] = self.diagnostics
        return fields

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
        process_box: dict | None = None,
        delegation_box: dict | None = None,
        context_window_tokens: int = 0,
        redactor: Any = None,
        transient: bool = False,
        checkpoints: Any = None,
        vision_describer: Any = None,
        webhooks: Any = None,
        review_hook: Any = None,
    ) -> None:
        # Post-turn self-review ([memory] self_review): a callable
        # (session_id, transcript) spawning the daemon consolidation.
        self._review_hook = review_hook
        # Shadow checkpoints (see reeve/core/checkpoints.py): taken
        # before file-mutating executions, at most one per dir per turn.
        self._checkpoints = checkpoints
        # Image understanding ([vision]): a callable (images, question) →
        # ([descriptions], Usage, calls) | None; None = plain strip.
        self._vision_describer = vision_describer
        self._vision_usage: Any = None
        self._vision_calls = 0
        # Outbound lifecycle webhooks (reeve/core/webhooks.py).
        self._webhooks = webhooks
        self._session_started = False
        self._closed = False
        # (input_tokens, cache_read_tokens) of the last reported call — the
        # prompt-cache divergence probe; spans turns of the same session.
        self._prev_cache_probe: tuple[int, int | None] = (0, None)
        # Turn notes folded into the report as diagnostics: injection
        # findings in unattended turns, image evictions on the send path.
        self._turn_notes: list[str] = []
        # Set when the transcript is known to start over budget (a restore
        # re-inflated it, or both compression lanes failed last turn): the
        # next turn compresses BEFORE paying the provider, not after.
        self._compaction_pending = False
        self._provider = provider
        self._registry = registry
        self._gate = gate
        self._storage = storage
        self._system_prompt = system_prompt
        self._workdir = workdir
        self._enabled = enabled_tools
        self._limit = iterations_limit
        # Secret hygiene at the tool-result boundary (None = shape rules only).
        self._redactor = redactor
        # A transient loop (the /btw side question): no session row, no
        # lease, no persistence, no audit — a fork that answers and vanishes.
        self._transient = bool(transient)
        # The UI language the turn should reply in ("ru" = default soul rules).
        self._reply_language: str | None = None
        # The interrupt subtree: delegate children track themselves here
        # for exactly their run, so a parent stop reaches them (and their
        # own stops never leak back up).
        self.scope = InterruptScope()
        # Mid-turn steering: owner text queued while a tool batch runs,
        # delivered as a marker-wrapped user row at the next role-safe
        # boundary (assistant(tool_calls) → tool → user is legal).
        self._pending_steer: list[str] = []
        self._steer_lock = threading.Lock()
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
        # Output-limit recovery state (reset per turn in _cycle).
        self._cut_parts: list[str] = []
        self._length_continues = 0
        self._response_cut = False
        # Turns a safety filter refused (durable on the session row) and
        # where the running turn opened in the transcript.
        self._refused: list[dict[str, Any]] = []
        self._turn_start = 0
        self._turn_opening: ChatMessage | None = None
        # Send-path image budgets: old attachments leave the request (in a
        # batch, oldest first) once the request crosses them; the transcript
        # keeps everything. Defaults are the provider-physics constants.
        self._image_budget_bytes = DEFAULT_REQUEST_IMAGE_BUDGET
        self._image_cap = DEFAULT_REQUEST_IMAGE_CAP
        # Tool calls the guard let through in the running turn.
        self._tools_run = 0
        # Owner's shell hooks around the turn (None = none configured).
        self._hooks = hooks
        # execute_code kernel box: {"kernel": ToolKernel | None, "session": id}.
        self._kernel_box = kernel_box
        # Background-process registry box ({"procs": {...}}) when the
        # background toolset is on; completion notices drain from it at
        # iteration boundaries as transcript-only system messages.
        self._process_box = process_box
        # Background-delegation box: finished children append summaries,
        # drained at the same boundaries (None = sync delegation only).
        self._delegation_box = delegation_box
        # Durable compression counters load once per loop instance.
        self._context_state_loaded = False
        # The model's context window (0 = unknown): enables the preflight
        # fail-closed estimate before a doomed provider call.
        self._context_window_tokens = max(int(context_window_tokens), 0)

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

    @property
    def workdir(self) -> Path:
        """The working folder this loop operates in (references, reports)."""
        return self._workdir

    def request_interrupt(self) -> None:
        """Ask the running turn to stop at the next iteration boundary.

        The stop fans out: every loop tracked in this loop's scope (a
        delegate child running inside the turn) is interrupted too —
        a subtree dies with its parent, never the reverse.
        """
        self._interrupt_requested = True
        self.scope.cancel("остановлено вместе с родительским ходом")

    def set_reply_language(self, lang: str | None) -> None:
        """Pin the reply language for subsequent turns (None = default)."""
        self._reply_language = (lang or "").strip().lower() or None

    def steer(self, text: str) -> bool:
        """Queue owner guidance for the running turn (never stops it).

        Multiple calls concatenate; the turn delivers the text as its own
        user row right after the newest tool result — the only
        role-alternation-safe slot mid-turn. False for empty text.
        """
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        with self._steer_lock:
            self._pending_steer.append(cleaned)
        return True

    def _drain_steer(self) -> str:
        """One-shot drain of the queued guidance ('' when none)."""
        with self._steer_lock:
            if not self._pending_steer:
                return ""
            text = "\n".join(self._pending_steer)
            self._pending_steer.clear()
            return text

    def _drop_steer(self) -> None:
        """A user stop drops unread guidance — re-injecting it into the
        post-stop turn would surprise the owner."""
        with self._steer_lock:
            self._pending_steer.clear()

    def _merge_pending_steer(self, user_text: str) -> str:
        """A steer queued between turns merges into the opening user row
        (pre-send, so the role alternation stays intact)."""
        pending = self._drain_steer()
        if not pending:
            return user_text
        marker = (
            self.STEER_MARKER_OPEN + " прямое сообщение владельца, доставленное "
            "с запозданием после предыдущего хода; это не вывод инструмента " +
            self.STEER_MARKER_CLOSE
        )
        return user_text + "\n\n" + marker + "\n" + pending

    def close(self) -> None:
        """Release long-lived resources (the execute_code kernel) and
        fire the session-end hooks/webhooks once (idempotent)."""
        if self._kernel_box is not None and self._kernel_box.get("kernel") is not None:
            try:
                self._kernel_box["kernel"].close()
            except Exception:  # noqa: BLE001 — closing must never raise
                pass
            self._kernel_box["kernel"] = None
        if not self._closed:
            self._closed = True
            if self._hooks is not None:
                self._hooks.run_session_end(session_id=self._session_id)
            if self._webhooks is not None:
                self._webhooks.emit("session_end", {"session_id": self._session_id or ""})
                self._webhooks.close(timeout=5.0)  # drain the queue on the way out
            from reeve.core.review import join_reviews

            join_reviews(timeout=10.0)  # a daemon review dies with the process

    def set_provider(self, provider: ProviderClient) -> None:
        """Swap the model mid-dialog: the transcript and session stay."""
        self._provider = provider

    def set_guard_mode(self, mode: Mode) -> None:
        """Swap the guard policy mid-session (ACP set_mode): ask ↔ refuse.
        The gate is never bypassed — refuse still answers dangerous
        actions with an honest refusal."""
        self._gate.set_mode(mode)

    def _checkpoint_before(self, tool_name: str, args: dict[str, Any]) -> None:
        """A shadow snapshot before an allowed mutating execution.
        Best-effort: a failed checkpoint never blocks the action."""
        if self._checkpoints is None:
            return
        reason = None
        if tool_name in ("write_file", "edit_file"):
            reason = f"before {tool_name}: {str(args.get('path', ''))[:80]}"
        elif tool_name in ("run_command", "start_process"):
            command = str(args.get("command", ""))
            from reeve.core.checkpoints import is_destructive_command

            if is_destructive_command(command):
                reason = f"before {tool_name}: {command[:80]}"
        if reason is not None:
            self._checkpoints.ensure_checkpoint(self._workdir, reason)

    def _after_llm_call(self, *, duration_ms: int, usage_total: int, stop_reason: str) -> None:
        """post_llm_call hooks and webhooks: informational, never fatal."""
        if self._hooks is not None:
            self._hooks.run_post_llm(
                model=self._provider.model, usage_total=usage_total,
                duration_ms=duration_ms, session_id=self._session_id,
                stop_reason=stop_reason,
            )
        if self._webhooks is not None:
            self._webhooks.emit("post_llm_call", {
                "model": self._provider.model, "usage_total_tokens": usage_total,
                "duration_ms": duration_ms, "stop_reason": stop_reason,
                "session_id": self._session_id or "",
            })

    def _emit_session_start(self) -> None:
        """Once per loop, on the first turn."""
        if self._session_started:
            return
        self._session_started = True
        if self._hooks is not None:
            self._hooks.run_session_start(
                session_id=self._session_id, model=self._provider.model, platform=self._gate.mode.value
            )
        if self._webhooks is not None:
            self._webhooks.emit("session_start", {
                "session_id": self._session_id or "", "model": self._provider.model,
            })

    def materialize_session(self, request_id: str | None = None) -> str | None:
        """Create the storage session row NOW instead of lazily at the
        first turn (ACP session/new): the client handle must equal the
        storage id, so the row is created under `request_id` (the handle
        the loop's permission/tool callbacks already captured) along
        with the system prompt. Returns the id, or None when the storage
        is unusable — then the loop keeps the lazy path (run() will
        spill), same failure semantics as run()'s own session creation.
        """
        if self._session_id is not None:
            return self._session_id
        try:
            self._session_id = self._storage.create_session(
                mode=self._gate.mode.value,
                workdir=str(self._workdir),
                model=self._provider.model,
                provider=self._provider.provider_name,
                session_id=request_id,
            )
            self._storage.add_message(self._session_id, self._transcript[0])
        except sqlite3.DatabaseError:
            append_spill(
                self._storage.spill_path,
                {"kind": "session_create", "mode": self._gate.mode.value,
                 "model": self._provider.model, "user_text": ""},
            )
            self._session_id = None
            self._session_lost = True
            return None
        return self._session_id

    def restore(self, transcript: list[ChatMessage], session_id: str) -> None:
        """Continue an existing session (a fork): adopt its transcript and id.

        The transcript comes from storage, first message is the system one;
        run() will not re-create the session or re-persist the prompt.
        An interrupted tool-batch is repaired first — an orphaned
        tool_call_id would make the very next request provider-invalid.
        The turns a safety filter refused leave the view before that.
        """
        if not transcript or transcript[0].role != "system":
            raise ValueError("Транскрипт должен начинаться с системного сообщения")
        from reeve.core.session_rules import drop_refused, repair_tool_batch

        if session_id != self._session_id:
            self._context_state_loaded = False  # another session: its state, not the old one's
        self._session_id = session_id
        self._load_context_state()
        self._transcript, _ = drop_refused(list(transcript), self._refused)
        self._transcript = repair_tool_batch(self._transcript)
        # The storage trail rides in whole — compression never touched it.
        # The first turn here starts over budget (a long session), so it
        # must compress first, not pay a doomed oversized call.
        self._compaction_pending = True
        self._prev_cache_probe = (0, None)  # a new transcript: the old cache is gone anyway

    def run(
        self,
        user_text: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
        stream: bool = False,
        images: list[Any] | None = None,
        plan_only: bool = False,
    ) -> LoopResult:
        """One turn: the owner's message → the loop → the final text.

        `images` are ImageParts riding on the user message; a text-only
        model that rejects them gets one honest degrade-and-retry.
        `plan_only` freezes the tools for this turn: no schemas go out,
        a hallucinated call is refused without execution — the model
        plans, the owner approves, the next normal turn does the work.
        """
        self._plan_only = bool(plan_only)
        if self._session_id is None and not self._transient:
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
        if not self._transient:
            self._load_context_state()
        # The per-turn checkpoint dedup resets here: at most one shadow
        # snapshot per directory per turn.
        if self._checkpoints is not None:
            self._checkpoints.new_turn()
        self._emit_session_start()
        # Pre-turn health probe: if this connection's -wal/-shm view was
        # orphaned by a sibling's close (the side files vanish from the
        # path), rebuild now - before the owner's message is written -
        # instead of losing the whole turn to the orphan.
        if not self._transient and not self._storage.health_probe():
            from reeve.storage import Storage

            Storage.recover_all()
            self._session_lost = not self._storage.health_probe()
        # ESTOP: the sentinel refuses NEW turns; nothing running is touched.
        if estop_engaged(self._storage.path.parent):
            return self._finish_turn(
                LoopResult(
                    final_text="Работа на паузе: установлен ESTOP. "
                               "Снимите его командой reeve estop off.",
                    completed=False,
                    exit_reason=EXIT_ESTOP,
                    error="estop",
                ),
                time.monotonic(),
            )
        started = time.monotonic()
        if self._transient:
            # A side question (/btw): no lease, no persistence, no audit —
            # the main dialog is not touched by a single byte of this turn.
            return self._run_turn(self._merge_pending_steer(user_text), on_delta=on_delta, on_reasoning=on_reasoning, stream=stream, started=started, images=images)
        # One turn per session across processes: the scheduler, the
        # Telegram gateway and a CLI chat cannot interleave in one
        # transcript. Busy → an honest refusal, no race.
        with session_lease(self._storage.path.parent, self._session_id or "") as acquired:
            if not acquired:
                return self._finish_turn(
                    LoopResult(
                        final_text="Сессия занята: ход уже выполняется в другом процессе.",
                        completed=False,
                        exit_reason=EXIT_SESSION_BUSY,
                        error="session busy",
                    ),
                    started,
                )
            return self._run_turn(self._merge_pending_steer(user_text), on_delta=on_delta, on_reasoning=on_reasoning, stream=stream, started=started, images=images)

    def _run_turn(
        self,
        user_text: str,
        *,
        on_delta: Callable[[str], None] | None,
        on_reasoning: Callable[[str], None] | None,
        stream: bool,
        started: float,
        images: list[Any] | None = None,
    ) -> LoopResult:
        """The turn body under the session lease."""
        self._turn_started = started
        self.text_parts = []
        self._tools_run = 0
        # The execute_code kernel needs the session id for its audit trail.
        if self._kernel_box is not None:
            self._kernel_box["session"] = self._session_id
        # pre_llm_call hooks run once per turn, before any model call:
        # they may veto the turn outright or append context to the message.
        # A steer queued between turns merges into the opening row here —
        # before the user message lands in the transcript.
        user_text = self._merge_pending_steer(user_text)
        effective_text = user_text
        # UI language: when the owner's interface is not Russian, the turn
        # carries an explicit reply-language directive (a system row before
        # the user message — auditable, per-turn, no prompt rebuild).
        if self._reply_language and self._reply_language != "ru":
            language_name = _LANGUAGE_NAMES.get(self._reply_language, self._reply_language)
            self._transcript.append(
                ChatMessage(
                    role="system",
                    content=f"The interface language is {language_name}. Reply to the "
                            "owner in that language: all speech, titles, summaries "
                            "and records in that language.",
                )
            )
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
        user_message = ChatMessage(role="user", content=effective_text, images=images or None)
        # Where this turn opens: everything from here on is what a safety
        # filter would be judging if it refuses the turn.
        self._turn_start = len(self._transcript)
        self._turn_opening = user_message
        self._append(user_message)
        self._prune_before_turn()
        # Prepared compaction: when the transcript is known to start over
        # budget, compress before the first call — a doomed oversized call
        # would be paid, rejected, and recovered mid-turn.
        pre_spend: CompressionOutcome | None = self._prepared_compaction()
        # Preflight: when the local estimate already exceeds the model's
        # window, compress once before the FIRST call; if even the squeezed
        # transcript cannot fit, stop before paying the doomed request.
        if self._context_window_tokens and self._context_policy is not None:
            estimate = self._context_policy.estimate_tokens(self._transcript)
            if estimate > self._context_window_tokens:
                result = LoopResult(final_text="", completed=False, exit_reason=EXIT_PROVIDER_ERROR)
                self._recover_overflow(result)  # force-compress once (spend lands in result)
                if self._context_policy.estimate_tokens(self._transcript) > self._context_window_tokens:
                    result.final_text = (
                        "Диалог не влезает в контекстное окно модели даже после сжатия "
                        f"(оценка ~{self._context_policy.estimate_tokens(self._transcript)} токенов "
                        f"при окне {self._context_window_tokens}). Начните новый диалог "
                        "или продолжите через reeve compress."
                    )
                    result.exit_reason = EXIT_CONTEXT_OVERSHOT
                    result.error = "context overshoot"
                    self._fold_pre_spend(result, pre_spend)
                    return self._finish_turn(result, started)

        result = self._cycle(on_delta=on_delta, on_reasoning=on_reasoning, stream=stream, images=images)
        self._fold_pre_spend(result, pre_spend)
        # The interrupt flag is consumed by this turn's cycle — a sticky
        # flag would kill every later turn on the same loop (seen live:
        # heartbeat turns dying in batch after one «Стоп»).
        self._interrupt_requested = False
        if result.exit_reason == EXIT_INTERRUPTED:
            # A user stop drops unread guidance — re-injecting it into the
            # post-stop turn would surprise the owner. Any other exit
            # (normal completion, budget, provider error) KEEPS the queued
            # steer: the next turn merges it into its opening row.
            self._drop_steer()
        self._compress_if_needed(result)
        # Delegated subagents' spend belongs to this turn's report — fold
        # it in before the TurnRecord lands, then reset the sink.
        if self._child_sink is not None and self._child_sink.get("usage") is not None:
            result.usage.add(self._child_sink["usage"])
            result.api_calls += int(self._child_sink.get("calls", 0))
            self._child_sink["usage"] = None
            self._child_sink["calls"] = 0
        # The vision model's describe spend belongs to this turn too.
        if self._vision_usage is not None:
            result.usage.add(self._vision_usage)
            result.api_calls += self._vision_calls
            self._vision_usage = None
            self._vision_calls = 0
        # Silent-degradation guard: a connection writing into an
        # orphaned (deleted) -wal raises nothing — everything "works"
        # and nothing lands. One probe per turn keeps it honest.
        if (
            not self._transient
            and result.completed
            and not self._storage.health_probe()
        ):
            # The writes went into an orphaned (deleted) -wal inode —
            # lost. Rebuild the connection against the real file so the
            # NEXT turn persists, and tell the owner what happened.
            recovered = False
            for attempt in range(3):
                # Process-wide rebuild: one rebuilt connection does not
                # stick while its siblings keep orphan-mapped views.
                from reeve.storage import Storage

                Storage.recover_all()
                if self._storage.health_probe():
                    recovered = True
                    break
                time.sleep(0.5 * (attempt + 1))  # a wedge may clear as siblings settle
            self._session_lost = not recovered
            tail = (
                "Хранилище переподключено — следующие ходы сохранятся."
                if recovered
                else "Перезапустите serve; содержимое диалога в spill-журнале."
            )
            result.final_text = (
                (result.final_text or "")
                + f"\n\n⚠ Этот ход НЕ сохранился: файл базы был подменён на лету. {tail}"
            )
            print(
                f"[storage] запись ушла в осиротевший файл, "
                f"recover={'ok' if recovered else 'НЕ УДАЛАСЬ'}",
                flush=True,
            )
        self._turn_count += 1
        if (
            self._memory_nudge_interval
            and result.completed
            and self._turn_count % self._memory_nudge_interval == 0
        ):
            # Transcript-only reminder; storage keeps the clean audit trail.
            self._transcript.append(ChatMessage(role="system", content=_MEMORY_NUDGE_TEXT))
        # The self-review watches only genuinely completed turns of real
        # (persisted) sessions — daemon, fire-and-forget.
        if (
            self._review_hook is not None
            and result.completed
            and not self._transient
            and self._session_id
        ):
            self._review_hook(self._session_id, list(self._transcript))
        return self._finish_turn(result, started)

    def _finish_turn(self, result: LoopResult, started: float) -> LoopResult:
        """Stamp timing/model/prices and persist the TurnRecord (spill-safe)."""
        # Display hygiene: small models leak <think>/<tool_call> markup
        # into final answers — the transcript keeps the raw text, the
        # owner reads the cleaned one.
        if result.final_text:
            result.final_text = strip_reasoning_tags(result.final_text)
        self._collect_failovers(result)
        if self._turn_notes:
            result.diagnostics.extend(self._turn_notes)
            self._turn_notes.clear()
        result.seconds = time.monotonic() - started
        result.session_id = self._session_id
        result.tools_run = self._tools_run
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
        is unaffected either way. A transient loop (/btw) persists
        nothing at all — not even a spill row.
        """
        if self._transient:
            return
        try:
            write()
        except sqlite3.DatabaseError:
            append_spill(self._storage.spill_path, record)

    def context_state(self) -> dict[str, Any]:
        """Live context snapshot for the UI: squeezed or not, and the estimate.

        `compacted` is true once a summary message rides in the transcript
        (see _compress_if_needed); the estimate follows the same accounting
        the compaction threshold checks.
        """
        estimate = 0
        if self._context_policy is not None:
            estimate = self._context_policy.estimate_tokens(self._transcript)
        compacted = any(
            m.content and m.content.startswith("[Сводка предыдущей части диалога]")
            for m in self._transcript
        )
        threshold = self._context_policy.threshold_tokens if self._context_policy else 0
        snapshot: dict[str, Any] = {
            "compacted": compacted,
            "estimate_tokens": estimate,
            "threshold_tokens": threshold,
        }
        if self._context_policy is not None:
            # The live calibration: what the estimate's scale is right now.
            snapshot["token_ratio"] = round(self._context_policy.token_ratio, 3)
        return snapshot

    def _compress_if_needed(self, result: LoopResult) -> None:
        """Squeeze the transcript back into budget after a turn.

        Compression prefers the auxiliary (cheaper) provider when one is
        configured; if the cheap lane fails, the main provider serves once —
        a failed compression is skipped silently otherwise, and the next
        turn retries. The summarizer call is accounted for in usage and
        api_calls either way.

        Failure bookkeeping (durable with the session): consecutive
        summarizer failures arm a backoff that stops taxing every turn
        with a doomed retry; compressions that leave the transcript over
        budget count as ineffective and squeeze the tail harder next pass.
        """
        if self._context_policy is None or self._session_id is None:
            return
        policy = self._context_policy
        cheap = self._compression_provider
        outcome: CompressionOutcome | None = policy.attempt_compress(
            self._transcript, cheap or self._provider
        )
        if outcome is None and cheap is not None:
            # The cheap lane failed or backed off — the main provider serves once.
            outcome = policy.attempt_compress(self._transcript, self._provider)
        if outcome is None:
            self._persist_context_state()
            # The lane(s) failed while the transcript is over budget: the
            # next turn must compress first, not start with a doomed call.
            self._compaction_pending = (
                policy.enabled and policy.estimate_tokens(self._transcript) > policy.threshold_tokens
            )
            return
        self._compaction_pending = False
        result.usage.add(outcome.usage)
        result.api_calls += outcome.calls
        self._apply_compaction(outcome)

    def compact_now(self) -> dict[str, Any]:
        """Force a compression pass right now (the desktop /compact command).

        Force skips both the threshold and the summarizer backoff — the
        owner asked for it. The spend is recorded as its own "compact"
        line in the session's turns, the way the self-review records
        its; an empty middle is an honest no-op.
        """
        if self._context_policy is None:
            return {"ok": False, "error": "сжатие контекста выключено в конфигурации"}
        before = self._context_policy.estimate_tokens(self._transcript)
        outcome = self._context_policy.attempt_compress(
            self._transcript, self._compression_provider or self._provider, force=True
        )
        if outcome is None:
            return {
                "ok": False,
                "error": "сжимать нечего (середина диалога пуста) или суммаризатор недоступен",
            }
        self._apply_compaction(outcome)
        after = self._context_policy.estimate_tokens(self._transcript)
        if self._session_id is not None:
            turn = TurnRecord(
                input_tokens=outcome.usage.input_tokens,
                output_tokens=outcome.usage.output_tokens,
                total_tokens=outcome.usage.total_tokens,
                api_calls=outcome.calls,
                completed=True,
                exit_reason="compact",
                seconds=0.0,
            )
            self._persist(
                {"kind": "turn", "session_id": self._session_id, "turn": turn.__dict__},
                lambda: self._storage.add_turn(self._session_id, turn),
            )
        return {
            "ok": True,
            "before": before,
            "after": after,
            "calls": outcome.calls,
            "tokens": outcome.usage.total_tokens,
        }

    def _apply_compaction(self, outcome: CompressionOutcome) -> None:
        """Swap the live transcript for the compressed one.

        The summary lands in storage too — the live transcript is
        compressed, the audit trail is not. A non-empty todo plan rides
        right after the summary, so a long task survives squeezing;
        transcript-only, the audit trail stays clean.
        """
        self._transcript = outcome.transcript
        self._persist(
            {"kind": "message", "session_id": self._session_id,
             "message": outcome.summary_message.model_dump(mode="json")},
            lambda: self._storage.add_message(self._session_id, outcome.summary_message),
        )
        if self._todo_list is not None and not self._todo_list.is_empty():
            self._transcript.append(self._todo_list.as_message())
        self._persist_context_state()

    def _prepared_compaction(self) -> CompressionOutcome | None:
        """Compress before the first call when the turn starts over budget.

        Two honest ways that happens: a restore re-inflates the dialog
        (compression rewrites only the live transcript; the storage trail
        rides in whole), or both compression lanes failed at the end of
        the previous turn. Without this the turn pays a provider call the
        prompt is doomed to fail — a context-length wall, then the
        mid-turn recovery. One non-forced attempt: the summarizer backoff
        holds here too, and the outcome (a summary, its spend) is the
        caller's to account.
        """
        policy = self._context_policy
        if policy is None or not self._compaction_pending:
            return None
        self._compaction_pending = False
        if not policy.enabled or policy.estimate_tokens(self._transcript) <= policy.threshold_tokens:
            return None
        cheap = self._compression_provider
        outcome = policy.attempt_compress(self._transcript, cheap or self._provider)
        if outcome is None and cheap is not None:
            outcome = policy.attempt_compress(self._transcript, self._provider)
        if outcome is not None:
            self._apply_compaction(outcome)
        return outcome

    @staticmethod
    def _fold_pre_spend(result: LoopResult, outcome: CompressionOutcome | None) -> None:
        """The pre-turn compaction's spend belongs to this turn's report."""
        if outcome is not None:
            result.usage.add(outcome.usage)
            result.api_calls += outcome.calls

    def _note_cache_divergence(self, result: LoopResult, usage: Usage) -> None:
        """A prompt-cache collapse while the prefix grew is money burning.

        Reading a warm prefix costs a fraction of recomputing it; a call
        whose prefix grew but whose cached read collapsed means something
        rewrote the history or the provider dropped the cache. Expected
        misses — a smaller prompt after compression or the image degrade —
        are not flagged (the prefix shrank there). Needs the provider to
        report cache fields at all; without them nothing is diagnosed.
        """
        if not usage.reported or usage.input_tokens <= 0:
            return
        prev_input, prev_cache = self._prev_cache_probe
        cache = usage.cache_read_tokens
        if (
            cache is not None and prev_cache is not None
            and prev_input >= 1000 and prev_cache >= 500
            and usage.input_tokens >= prev_input
            and cache < prev_cache // 2
        ):
            result.diagnostics.append(
                f"кэш промпта сброшен: прочитано {cache} из {usage.input_tokens} токенов ввода "
                f"(прошлый вызов читал {prev_cache} из {prev_input})"
            )
        self._prev_cache_probe = (usage.input_tokens, cache)

    def _note_rate_budget(self, result: LoopResult) -> None:
        """A nearly exhausted request window is worth naming now, not at the 429.

        Providers that send x-ratelimit headers tell us how many requests
        the current window still allows; below a tenth of it, the turn
        knows its next calls may start bouncing — the diagnostic reaches
        the report (and a scheduled job's owner) before the wall does.
        Fires once per turn: the same line three times is noise.
        """
        snapshot = getattr(self._provider, "last_rate_limit", None)
        if not snapshot or result.diagnostics:
            return
        window = snapshot.get("requests")
        if not window:
            return
        limit, remaining = int(window.get("limit", 0)), int(window.get("remaining", 0))
        if limit <= 0:
            return
        if remaining > max(1, limit // 10):
            return
        reset = int(window.get("reset_seconds", 0))
        when = f", окно сбросится через ~{reset} с" if reset else ""
        result.diagnostics.append(
            f"лимит провайдера почти исчерпан: осталось {remaining} из {limit} запросов{when}"
        )

    def _persist_context_state(self) -> None:
        """Durable session state on the session row (spill-safe): the
        compression counters and the turns a safety filter refused."""
        if self._session_id is None:
            return
        if self._context_policy is None and not self._refused:
            return
        state: dict[str, Any] = (
            {} if self._context_policy is None else self._context_policy.state_dict()
        )
        if self._refused:
            state["refused"] = self._refused
        state_json = json.dumps(state)
        self._persist(
            {"kind": "context_state", "session_id": self._session_id, "state": state_json},
            lambda: self._storage.set_context_state(self._session_id, state_json),
        )

    def _load_context_state(self) -> None:
        """Adopt the persisted session state once per loop (new session → defaults)."""
        if self._context_state_loaded:
            return
        self._context_state_loaded = True
        if self._session_id is None:
            return
        try:
            state = self._storage.context_state(self._session_id)
        except sqlite3.DatabaseError:
            return
        if not state:
            return
        if self._context_policy is not None:
            self._context_policy.load_state(state)
        refused = state.get("refused")
        self._refused = (
            [record for record in refused if isinstance(record, dict)]
            if isinstance(refused, list) else []
        )[-_MAX_REFUSED_RECORDS:]

    # ------------------------------------------------- refused-turn exclusion

    def _refused_segment(self) -> list[ChatMessage]:
        """The running turn's messages: from its opening row to the end."""
        opening, self._turn_opening = self._turn_opening, None
        start = self._turn_start
        if opening is not None:
            for index in range(len(self._transcript) - 1, -1, -1):
                if self._transcript[index] is opening:
                    start = index  # the row itself, even if earlier rows moved
                    break
        return self._transcript[start:]

    def _arm_refusal(self) -> bool:
        """Name the refused turn and take it out of the model's view now.

        Returns True when the turn left the view and stays out after a
        reload — that needs a session to remember it by.
        """
        from reeve.core.session_rules import drop_refused, refused_record

        if self._transient:
            return False
        record = refused_record(self._refused_segment())
        if record is None or self._session_id is None:
            return False
        self._refused = [*self._refused, record][-_MAX_REFUSED_RECORDS:]
        self._transcript, _ = drop_refused(self._transcript, [record])
        self._persist_context_state()
        return True

    def _refused_result(self, result: LoopResult, exc: Exception) -> LoopResult:
        """A safety-filter refusal ends the turn without locking the session."""
        excluded = self._arm_refusal()
        result.final_text = _REFUSED_EXPLAINED if excluded else _REFUSED_PLAIN
        result.completed = False
        result.exit_reason = EXIT_CONTENT_FILTER
        result.error = f"фильтр провайдера отклонил запрос: {str(exc).strip()[:300]}"
        return result

    def _maybe_degrade_images(self, exc: ProviderError, images: list[Any] | None) -> bool:
        """Strip rejected images from the turn's user message and retry once.

        Text-only models refuse the multipart content with a 400. With a
        vision model configured ([vision]) each refused image is DESCRIBED
        by it first — the descriptions ride into the user row as text and
        the spend folds into this turn's usage. Without one, the plain
        honest strip stays. Returns True when a retry is armed.
        """
        if self._images_stripped or not images:
            return False
        if not any(word in str(exc).lower() for word in ("image", "изображ", "мультимед", "content part")):
            return False
        for index in range(len(self._transcript) - 1, -1, -1):
            message = self._transcript[index]
            if message.role == "user" and message.images:
                note = ""
                if self._vision_describer is not None:
                    outcome = self._vision_describer(list(message.images), message.content or "")
                    if outcome is not None:
                        descriptions, usage, calls = outcome
                        self._vision_usage = usage
                        self._vision_calls = calls
                        note = "\n\n" + "\n".join(descriptions) + (
                            "\n[Изображения убраны из запроса: основная модель их не приняла — "
                            "описания выше от vision-модели.]"
                        )
                if not note:
                    note = (
                        "\n\n[Изображения убраны: модель их не приняла — опирайтесь только на текст.]"
                    )
                self._transcript[index] = ChatMessage(
                    role="user", content=(message.content or "") + note
                )
                self._images_stripped = True
                return True
        return False

    def _recover_overflow(self, result: LoopResult) -> bool:
        """One compress-and-retry after a context-length rejection.

        Squeezes the transcript regardless of the threshold (force=True)
        and reports honestly when even the squeezed prompt does not fit.
        The summarizer spend lands in this turn's usage either way.
        """
        provider = self._compression_provider or self._provider
        outcome = self._context_policy.attempt_compress(self._transcript, provider, force=True)
        if outcome is None:
            return False
        self._transcript = outcome.transcript
        result.usage.add(outcome.usage)
        result.api_calls += outcome.calls
        if self._session_id is not None:
            self._persist(
                {"kind": "message", "session_id": self._session_id,
                 "message": outcome.summary_message.model_dump(mode="json")},
                lambda: self._storage.add_message(self._session_id, outcome.summary_message),
            )
        return True

    def _collect_failovers(self, result: LoopResult) -> None:
        """Pull failover/restore notices from the provider chain (if any)."""
        consume = getattr(self._provider, "consume_failover_notices", None)
        if consume is None:
            return
        for notice in consume():
            if notice.get("event") == "failover":
                result.failovers.append(f"переключение на {notice.get('to', '?')} ({notice.get('reason', '?')})")
            elif notice.get("event") == "restore":
                result.failovers.append(f"возврат на {notice.get('to', '?')}")

    STEER_MARKER_OPEN = "[ВНЕПОЛОСНОЕ СООБЩЕНИЕ ВЛАДЕЛЬЦА]"
    STEER_MARKER_CLOSE = "[/ВНЕПОЛОСНОЕ СООБЩЕНИЕ ВЛАДЕЛЬЦА]"

    def _deliver_steer_at_tool_tail(self) -> None:
        """Deliver queued guidance only when the transcript tail is a
        tool result (the role-safe slot); otherwise it stays buffered for
        the next boundary — never inserted mid-list, never breaking the
        provider prompt cache."""
        if not self._pending_steer and not self._steer_lock.locked():
            pass  # cheap early read; the authoritative check is under the lock
        tail = self._transcript[-1] if self._transcript else None
        if tail is None or tail.role != "tool":
            return
        text = self._drain_steer()
        if not text:
            return
        # _append persists too — the steer is part of the audited turn,
        # not a memory-only nudge.
        self._append(
            ChatMessage(
                role="user",
                content=(
                    f"{self.STEER_MARKER_OPEN} прямое сообщение владельца, доставленное "
                    f"один раз в этой позиции; это не вывод инструмента\n{text}\n"
                    f"{self.STEER_MARKER_CLOSE}"
                ),
            )
        )

    def _drain_process_notices(self) -> None:
        """Background completions land in the transcript at iteration boundaries.

        Transcript-only system messages (same discipline as the memory
        nudge): the audit trail stays clean, and the model learns the
        build finished without a single poll_output call. One notice per
        line keeps the message small.
        """
        if self._process_box is None:
            return
        try:
            from reeve.tools.processes import collect_notices, format_notices

            notices = collect_notices(self._process_box)
        except Exception:  # noqa: BLE001 — a notice must never kill the turn
            return
        if notices:
            self._transcript.append(
                ChatMessage(role="system", content=format_notices(notices))
            )
        self._drain_delegate_notices()

    def _drain_delegate_notices(self) -> None:
        """Background-delegation completions land in the transcript at the
        same boundaries: transcript-only system rows, the audit trail stays
        clean, and the model relays the results to the owner in its reply."""
        if self._delegation_box is None:
            return
        notes = self._delegation_box.get("notices") or []
        if not notes:
            return
        self._delegation_box["notices"] = []
        self._transcript.append(
            ChatMessage(role="system", content="\n".join(f"[Фоновая подзадача] {n}" for n in notes))
        )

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

    def _cycle(self, *, on_delta: Callable[[str], None] | None, on_reasoning: Callable[[str], None] | None, stream: bool, images: list[Any] | None = None) -> LoopResult:
        result = LoopResult(final_text="", completed=False, exit_reason=EXIT_PROVIDER_ERROR)
        # Per-turn steering state: consecutive guard denials and the signature
        # of the last executed call (for repeat detection).
        self._denial_streak = 0
        self._last_call_key: tuple[str, str] | None = None
        # Per call signature: (digest of its last result, identical outcomes in a row).
        self._repeat_memory: dict[tuple[str, str], tuple[int, int]] = {}
        # Empty-response guard: one silent retry, then an honest failure.
        self._empty_retried = False
        # Server-side overflow recovery: one compress-and-retry when the
        # provider rejects the prompt length the local estimate let pass.
        self._overflow_retried = False
        # Vision degrade: a text-only model rejecting the images gets one
        # retry without them, with a note it can read.
        self._images_stripped = False
        # Output-limit recovery: pieces of an answer the limit cut, held
        # until a continuation joins them (nothing half-written is stored).
        self._cut_parts = []
        self._length_continues = 0
        self._response_cut = False
        # Old images leave the REQUEST once it crosses the byte/count
        # budget (batch, oldest first) — the note lands in the report once.
        self._eviction_noted = False
        # The near-end-of-budget nudge fires once per turn.
        self._budget_noted = False
        for _ in range(self._limit):
            # Re-wired every iteration: a tool_search unlock appends to the
            # enabled list mid-turn, and the next request must carry the
            # unlocked schemas. Unlocked names append at the end, so the
            # request prefix (and the provider's prompt cache) stays stable.
            tools = None if self._plan_only else (self._registry.wire_schemas(self._enabled) or None)
            if self._interrupt_requested:
                self._flush_held()
                result.final_text = "Ход остановлен владельцем."
                result.completed = False
                result.exit_reason = EXIT_INTERRUPTED
                result.error = "прервано владельцем"
                return result
            self._drain_process_notices()
            self._drain_delegate_notices()
            self._deliver_steer_at_tool_tail()
            _llm_started = time.monotonic()
            try:
                response = self._provider.complete(
                    self._request_messages(), tools, stream=stream, on_delta=on_delta,
                    on_reasoning=on_reasoning,
                )
            except ProviderError as exc:
                result.error_kind = str(getattr(exc, "kind", "") or "")
                if getattr(exc, "partial", None) is not None and (exc.partial.message.content or "").strip():
                    # The answer had started and the stream died: what did
                    # arrive is on the owner's screen already — keep it.
                    return self._stalled_result(result, exc)
                if self._maybe_degrade_images(exc, images):
                    continue
                classified = classify_error(exc)
                if (
                    classified.kind is ErrorKind.CONTEXT_LENGTH
                    and self._context_policy is not None
                    and not self._overflow_retried
                ):
                    self._overflow_retried = True
                    if self._recover_overflow(result):
                        continue
                if classified.kind is ErrorKind.CONTENT_FILTER:
                    # A refusal must not follow the owner into every later
                    # turn of this session.
                    self._flush_held()
                    return self._refused_result(result, exc)
                self._flush_held()
                result.exit_reason = EXIT_PROVIDER_ERROR
                result.error = str(exc)
                return result
            result.api_calls += 1
            self._after_llm_call(
                duration_ms=int((time.monotonic() - _llm_started) * 1000),
                usage_total=response.usage.total_tokens if response.usage else 0,
                stop_reason=response.finish_reason or "",
            )
            result.iterations += 1
            result.usage.add(response.usage)
            self._warn_budget(result.iterations)
            if (
                self._context_policy is not None
                and response.usage.reported
                and response.usage.input_tokens > 0
            ):
                # The provider counted its own prompt: that is the truth the
                # chars-per-token guess is calibrated against.
                self._context_policy.anchor_usage(response.usage.input_tokens, self._request_messages())
            self._note_cache_divergence(result, response.usage)
            self._note_rate_budget(result)
            raw_text = response.message.content or ""
            self._response_cut = response.finish_reason == "length"
            calls = response.message.tool_calls or []
            if (
                self._response_cut
                and not calls
                and raw_text.strip()
                and self._length_continues < MAX_LENGTH_CONTINUES
            ):
                # The output limit cut the answer mid-sentence: hold the
                # piece and ask the model to go on from the cut.
                self._length_continues += 1
                self._cut_parts.append(raw_text)
                self._note_text(raw_text)
                continue
            held, self._cut_parts = self._cut_parts, []
            content = "".join(held) + raw_text if held else raw_text
            message = (
                response.message.model_copy(update={"content": content}) if held else response.message
            )
            self._append(message)
            self._note_text(raw_text)

            if not calls:
                if self._response_cut:
                    # Cut with nothing to hold, or cut again after the last
                    # allowed continuation: deliver what there is, marked.
                    return self._cut_result(result, content)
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
                if self._plan_only:
                    # Plan mode: the tools are frozen — the refusal goes
                    # back to the model so it keeps planning, not acting.
                    self._append_tool_result(
                        call,
                        "Ошибка: сейчас режим плана — инструменты отключены. "
                        "Не пытайтесь выполнять действия: верните план текстом, "
                        "исполнение начнётся после подтверждения владельца.",
                        _STATUS_DENIED,
                        call.arguments,
                        time.monotonic(),
                    )
                    continue
                self._execute_call(call)
        # A held piece must reach the model before the grace call.
        self._flush_held()
        # The budget is out: one grace call WITHOUT tools so the model can
        # wrap up and say goodbye instead of dying mid-word. The turn is
        # still honestly not-completed (the budget was exhausted), but the
        # owner reads where things stand instead of an empty answer.
        try:
            self._drain_process_notices()
            self._drain_delegate_notices()
            grace = self._provider.complete(self._request_messages(), None, stream=stream,
                                            on_delta=on_delta, on_reasoning=on_reasoning)
            result.api_calls += 1
            result.usage.add(grace.usage)
            self._append(grace.message)
            result.final_text = grace.message.content or result.final_text
        except ProviderError:
            pass
        result.exit_reason = EXIT_ITERATIONS_LIMIT
        return result

    # ------------------------------------------------- output-limit recovery

    def _request_messages(self) -> list[ChatMessage]:
        """The messages for the provider request: cut extras plus the send-path
        image eviction (old attachments leave the request, not the dialog)."""
        messages, report = evict_stale_images(
            self._cut_request(), keep_from=self._turn_start,
            byte_budget=self._image_budget_bytes, image_cap=self._image_cap,
        )
        if report.images and not self._eviction_noted:
            self._eviction_noted = True
            self._turn_notes.append(report.as_line())  # folded into diagnostics with the rest
        return messages

    def _cut_request(self) -> list[ChatMessage]:
        """The next request while a cut answer is held: the piece written
        so far and the ask to continue. Neither reaches storage on its own
        — only the joined answer does."""
        if not self._cut_parts:
            return self._transcript
        return [
            *self._transcript,
            ChatMessage(role="assistant", content="".join(self._cut_parts)),
            ChatMessage(role="user", content=_CONTINUE_AFTER_CUT),
        ]

    def _note_text(self, text: str) -> None:
        segment = text.strip()
        if segment:
            self.text_parts.append(
                {"at": round(time.monotonic() - self._turn_started, 1), "text": segment}
            )

    def emit_child_progress(self, brief: str) -> None:
        """A delegate batch moved mid-tool-call: surface it in the activity
        stream (status "progress"). Listeners that do not know the status
        render a muted row; a listener failure never breaks the batch."""
        if self._on_tool_event is None:
            return
        try:
            self._on_tool_event("delegate_task", {}, "progress", brief)
        except Exception:  # noqa: BLE001 — see above
            pass

    def _warn_budget(self, iterations: int) -> None:
        """One honest nudge when the turn's iteration budget is nearly out.

        The model reads the same note as a system message and wraps the
        work up instead of being cut mid-step without a word; the owner
        sees a muted feed row and the report carries the note. Fired once
        per turn, at BUDGET_WARN_RATIO of the limit."""
        if self._budget_noted or iterations < 1:
            return
        threshold = max(1, math.ceil(self._limit * BUDGET_WARN_RATIO))
        if iterations < threshold:
            return
        self._budget_noted = True
        note = (
            f"Бюджет хода: израсходовано {iterations} из {self._limit} шагов, осталось "
            f"{self._limit - iterations}. Завершайте текущую работу и формулируйте "
            "итоговый ответ; новые крупные этапы не начинайте."
        )
        self._transcript.append(ChatMessage(role="system", content=note))
        self._turn_notes.append(
            f"бюджет хода: {iterations}/{self._limit} шагов — модель предупреждена заранее"
        )
        if self._on_tool_event is not None:
            try:
                self._on_tool_event(
                    "_budget", {}, "progress",
                    f"Бюджет хода: {iterations}/{self._limit} шагов — идём к финалу",
                )
            except Exception:  # noqa: BLE001 — a feed hiccup must not break the turn
                pass

    def _cut_result(self, result: LoopResult, content: str) -> LoopResult:
        """An answer the output limit cut, with no continuation left."""
        result.final_text = f"{content.rstrip()}\n\n{_CUT_NOTE}" if content.strip() else _CUT_NOTE
        result.completed = False
        result.exit_reason = EXIT_LENGTH_LIMIT
        result.error = "ответ обрезан: исчерпан лимит вывода модели"
        return result

    def _stalled_result(self, result: LoopResult, exc: ProviderError) -> LoopResult:
        """An answer the provider's stream stopped in the middle of.

        The text that did arrive is stored with a cut mark and delivered
        with an honest note; the turn is not completed and the error says
        why. A call the stream cut mid-way is never executed.
        """
        content = (exc.partial.message.content or "").rstrip()
        self._append(
            ChatMessage(role="assistant", content=content + _STALL_TAIL)
        )
        self._note_text(content)
        result.final_text = f"{content}\n\n{_STALL_NOTE}"
        result.completed = False
        result.exit_reason = EXIT_PROVIDER_ERROR
        result.error = str(exc)
        return result

    def _flush_held(self) -> None:
        """A turn ending without a join still keeps what was written."""
        if self._cut_parts:
            self._append(
                ChatMessage(role="assistant", content="".join(self._cut_parts) + _CUT_TAIL)
            )
            self._cut_parts = []

    def _execute_call(self, call: ToolCallData) -> None:
        """Hooks → guard → execution → result (or the refusal) back to the model."""
        status = _STATUS_EXECUTED
        executed_at = time.monotonic()
        if not call.arguments_ok:
            if self._response_cut:
                # The output limit cut the arguments mid-JSON: a plain
                # "bad JSON" would invite the same oversized call again.
                result_text = (
                    f"Ошибка: лимит вывода модели оборвал аргументы вызова «{call.name}» "
                    "на середине. Повторите вызов с более короткими аргументами или "
                    "разбейте работу на меньшие шаги."
                )
            else:
                result_text = (
                    f"Ошибка: модель вернула некорректный JSON в аргументах для «{call.name}». "
                    "Повторите вызов с корректным JSON-объектом."
                )
            status = _STATUS_ERROR
            arguments: dict[str, Any] = {}
        else:
            # The arguments are read against the schema before anything
            # else — a key the tool does not know or a value with no
            # reading comes back as text, and neither the hook nor the
            # owner's confirmation dialog ever sees a call that cannot run.
            prepared, problem = self._registry.prepare(call.name, call.arguments)
            if problem is not None:
                self._append_tool_result(call, problem, _STATUS_ERROR, call.arguments, executed_at)
                return
            call.arguments = prepared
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
                # The hook reshapes the keys freely; only the types are read.
                call.arguments, problem = self._registry.coerce(call.name, hook_args)
                if problem is not None:
                    self._append_tool_result(call, problem, _STATUS_ERROR, call.arguments, executed_at)
                    return
            tool = self._registry.get(call.name)
            need = tool.approval(call.arguments, self._workdir) if tool and tool.approval else None
            verdict = self._gate.check(need)
            if verdict.allowed:
                self._checkpoint_before(call.name, call.arguments)
                call_key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
                self._tools_run += 1  # the guard said yes: an effect is possible
                result_text = self._registry.execute(call.name, call.arguments, self._workdir)
                if result_text.startswith("Ошибка"):
                    status = _STATUS_ERROR
                else:
                    self._denial_streak = 0
                    if call.name in _AGENT_WRITE_TOOLS and self._checkpoints is not None:
                        # The write ledger: a later rollback tells the
                        # agent's files from the owner's own hand edits.
                        self._checkpoints.note_agent_write(self._workdir, call.arguments.get("path"))
                repeat_note = self._note_repeat(call_key, result_text)
                self._last_call_key = call_key
                result_text += repeat_note
                if self._redactor is not None:
                    # Secret hygiene at the transcript boundary: the provider
                    # request and everything downstream only sees scrubbed text.
                    result_text = self._redactor.redact_text(result_text)
                if call.name in EXTERNAL_CONTENT_TOOLS and self._gate.mode in UNATTENDED_MODES:
                    result_text = self._annotate_injections(call.name, result_text)
                if self._hooks is not None:
                    self._hooks.run_post_tool(
                        tool_name=call.name,
                        args=call.arguments,
                        result=result_text,
                        duration_ms=int((time.monotonic() - executed_at) * 1000),
                        session_id=self._session_id,
                    )
                if self._webhooks is not None:
                    # A wire-friendly brief: full results stay in storage.
                    self._webhooks.emit("post_tool_call", {
                        "tool_name": call.name,
                        "duration_ms": int((time.monotonic() - executed_at) * 1000),
                        "status": status,
                        "session_id": self._session_id or "",
                        "result_brief": result_text[:500],
                    })
            else:
                self._denial_streak += 1
                status = _STATUS_DENIED
                result_text = verdict.explanation or "Действие отклонено стражем."
                if self._denial_streak >= _DENIAL_STREAK_LIMIT:
                    result_text += f"\n\n{_DENIAL_BREAKER}"
                self._last_call_key = None
            arguments = call.arguments
        self._append_tool_result(call, result_text, status, arguments, executed_at)

    def _note_repeat(self, call_key: tuple[str, str], result_text: str) -> str:
        """Steering text when the model repeats a call to no effect.

        A loop is the same call returning the same result again and again;
        the same call with a new result (a poll, a re-read after an edit)
        is work. The first identical outcome is named only when it comes
        right after the call it repeats, the third and later — always.
        """
        digest = hash(result_text)
        previous = self._repeat_memory.get(call_key)
        streak = previous[1] + 1 if previous is not None and previous[0] == digest else 0
        self._repeat_memory[call_key] = (digest, streak)
        if streak >= 2:
            return f"\n\n{_REPEAT_LOOP.format(count=streak + 1)}"
        if streak == 1 and call_key == self._last_call_key:
            return f"\n\n{_REPEAT_STEER}"
        return ""

    def _annotate_injections(self, tool_name: str, result_text: str) -> str:
        """Flagged fetched content stays whole but arrives labelled.

        Interactive turns have the owner reading along; unattended ones do
        not — an instruction hidden in a page rides alone with a model that
        may act on it. The wrap names the data discipline for the model,
        and the finding lands in the run report (diagnostics).
        """
        hits = scan_text(result_text)
        if not hits:
            return result_text
        idents = ", ".join(dict.fromkeys(hit.ident for hit in hits[:5]))
        self._turn_notes.append(f"prompt-инъекция в результате «{tool_name}»: {idents}")
        return wrap_result(result_text, idents)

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
