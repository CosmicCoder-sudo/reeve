"""Session rules: pure policy functions the loop applies to a transcript.

Interrupted tool-batch repair: a crash or «Стоп» mid tool-batch leaves
assistant messages whose tool_calls never got results — the next request
is provider-invalid (an orphaned tool_call_id). The repair projects
synthetic tool rows: side-effect tools get an honest «effect unknown»
notice (the owner must inspect current state before retrying), provably
read-only tools get a no-effect notice. Pure string work, deterministic,
testable — the storage layer and restore paths call it inside their flow.
"""

from __future__ import annotations

from reeve.providers.base import ChatMessage

# Tools whose execution cannot change anything outside the model's own
# view. Anything NOT listed (unknown tools, MCP tools) defaults to
# effect-capable — the honest default when we cannot prove safety.
READ_ONLY_TOOLS = frozenset({
    "read_file", "list_files", "search_files", "session_search",
    "session_read", "memory_read", "todo_read", "poll_output",
})

_UNKNOWN_EFFECT = "[Эффект неизвестен: ход был прерван во время вызова. Прежде чем повторять — проверьте текущее состояние (файл/процесс), возможно действие уже частично выполнено.]"
_NO_EFFECT = "[Вызов прерван до получения результата; действие ничего не изменяет — повторите при необходимости.]"


def repair_tool_batch(transcript: list[ChatMessage]) -> list[ChatMessage]:
    """Project synthetic tool rows for orphaned tool_calls; returns the
    transcript unchanged when nothing is orphaned."""
    answered: set[str] = {
        m.tool_call_id for m in transcript if m.role == "tool" and m.tool_call_id
    }
    repaired = False
    result: list[ChatMessage] = []
    for message in transcript:
        result.append(message)
        calls = message.tool_calls or []
        if message.role != "assistant" or not calls:
            continue
        orphaned = [call for call in calls if call.id and call.id not in answered]
        if not orphaned:
            continue
        for call in orphaned:
            notice = _NO_EFFECT if call.name in READ_ONLY_TOOLS else _UNKNOWN_EFFECT
            result.append(
                ChatMessage(role="tool", content=notice, tool_call_id=call.id)
            )
        repaired = True
    return result if repaired else transcript
