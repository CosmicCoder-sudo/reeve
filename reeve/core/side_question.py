"""The /btw side question: an answer ABOUT the dialog, without touching it.

A transient fork of the agent loop replays the live transcript verbatim
(the tail is trimmed to end on a completed assistant text — strict
providers refuse a mid-turn cut, and trimming only the tail keeps the
request prefix warm for provider prompt caches), answers one question,
and disappears: no session row, no transcript write, no audit event, no
automation hooks. The tools stay in the request array (the same list the
main dialog sends) but execution is denied — the fork can read the
conversation, never mutate anything. The answer comes back as a string;
the usage lands in the session's turn accounting without messages.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

BTW_ITERATIONS_LIMIT = 3
TOOL_DENIED_TEXT = (
    "Ошибка: побочный вопрос (/btw) не может вызывать инструменты — "
    "ответьте прямо из контекста диалога."
)


@dataclass
class SideAnswer:
    answer: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    api_calls: int
    completed: bool


class _DenyingRegistry:
    """Delegates schemas to the real registry; denies execution.

    The request `tools[]` stays byte-identical to the main dialog's (warm
    prefix, honest shape), while every call lands as the denial text —
    the model gets one honest hint instead of a silent failure.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def wire_schemas(self, enabled: list[str] | None = None) -> list[dict[str, Any]]:
        return self._inner.wire_schemas(enabled)

    def names(self) -> list[str]:
        return self._inner.names()

    def get(self, name: str) -> Any:
        return self._inner.get(name)

    # The arguments are neither read nor judged: every call is denied the
    # same way, and the denial is the one hint the fork needs.
    def prepare(self, name: str, arguments: Any) -> tuple[Any, str | None]:
        del name
        return arguments, None

    def coerce(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        del name
        return arguments, None

    def execute(self, name: str, arguments: dict[str, Any], workdir: Path) -> str:
        del name, arguments, workdir
        return TOOL_DENIED_TEXT


def trim_snapshot_for_fork(transcript: list[Any]) -> list[Any]:
    """Drop trailing messages until the snapshot ends with assistant text.

    A mid-turn tail (an unresolved tool_call, a tool result, an in-flight
    user message) breaks role alternation on strict providers; trimming
    only the tail keeps the warm prefix for the provider prompt cache.
    """
    snapshot = list(transcript)
    while snapshot and snapshot[-1].role != "assistant":
        snapshot.pop()
    return snapshot


def answer_side_question(
    settings: Any,
    transcript: list[Any],
    question: str,
    *,
    workdir: Path | None = None,
    enabled: list[str] | None = None,
) -> SideAnswer:
    """One side answer; the main dialog is never written to."""
    from reeve.approval import Mode
    from reeve.core.session_rules import repair_tool_batch
    from reeve.runtime import build_loop

    snapshot = trim_snapshot_for_fork(transcript)
    if not snapshot:
        raise ValueError("Диалог пуст — побочному вопросу не о чем спрашивать.")
    fork = build_loop(
        settings,
        Mode.INTERACTIVE,
        confirm=lambda need: False,  # nobody beside the fork to ask — deny
        workdir=workdir,
        platform="chat",
        iterations_limit=BTW_ITERATIONS_LIMIT,
        transient=True,
    )
    fork._registry = _DenyingRegistry(fork._registry)
    if enabled is not None:
        fork._enabled = list(enabled)
    fork.restore(repair_tool_batch(snapshot), session_id="")
    # The honest steering line rides with the question; the denying
    # registry is the backstop if the model still tries a tool call.
    result = fork.run(
        question + "\n\n(Побочный вопрос: инструменты недоступны — ответь прямо из контекста диалога.)"
    )
    storage = getattr(fork, "_storage", None)
    if storage is not None:
        try:
            storage.close()
        except Exception:  # noqa: BLE001 — closing must never break the answer
            pass
    return SideAnswer(
        answer=result.final_text.strip(),
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        total_tokens=result.usage.total_tokens,
        api_calls=result.api_calls,
        completed=result.completed,
    )
