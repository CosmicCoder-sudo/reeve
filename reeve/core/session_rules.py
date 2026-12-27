"""Session rules: pure policy functions the loop applies to a transcript.

Interrupted tool-batch repair: a crash or «Стоп» mid tool-batch leaves
assistant messages whose tool_calls never got results — the next request
is provider-invalid (an orphaned tool_call_id). The repair projects
synthetic tool rows: side-effect tools get an honest «effect unknown»
notice (the owner must inspect current state before retrying), provably
read-only tools get a no-effect notice. Pure string work, deterministic,
testable — the storage layer and restore paths call it inside their flow.

Refused-turn exclusion: a provider's safety filter judges the whole
thread, so a refused turn left in the context refuses every later
message. The journal keeps the turn; the view the model reads drops it.
"""

from __future__ import annotations

import hashlib
from typing import Any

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


# ------------------------------------------------------ refused-turn exclusion

_REFUSED_NOTE = (
    "[Часть истории здесь исключена: провайдерский фильтр отклонил этот ход. "
    "Сообщение владельца и данные хода сохранены в журнале, модели не передаются.]"
)


def message_digest(message: ChatMessage) -> str:
    """A stable fingerprint of one message: role, text, call and result ids.

    Attachments stay out of it on purpose: a reloaded message may carry
    its images differently than the live one did.
    """
    calls = ",".join(call.id or "" for call in (message.tool_calls or []))
    raw = "\x1f".join((
        message.role,
        message.tool_call_id or "",
        message.content or "",
        calls,
    ))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def refused_record(segment: list[ChatMessage]) -> dict[str, str | int] | None:
    """Name a refused turn by its first and last message — stable across
    the live transcript, a reload from storage and a later compression."""
    if not segment:
        return None
    return {
        "first": message_digest(segment[0]),
        "count": len(segment),
        "last": message_digest(segment[-1]),
    }


def drop_refused(
    transcript: list[ChatMessage], records: list[dict[str, Any]]
) -> tuple[list[ChatMessage], int]:
    """Take the turns a safety filter refused out of what the model sees.

    A record matches a run of `count` messages whose first and last
    fingerprints agree; when the same run occurs twice the latest one
    is meant. The journal is not touched — only this view of it. Where a
    turn came out mid-dialog, the model reads one line about the gap.
    Returns the view and how many messages left it.
    """
    if not records:
        return transcript, 0
    digests = [message_digest(message) for message in transcript]
    spans: list[tuple[int, int]] = []
    for record in records:
        first, last = record.get("first"), record.get("last")
        try:
            count = int(record.get("count", 0))
        except (TypeError, ValueError):
            continue
        if not first or not last or count <= 0 or count > len(transcript):
            continue
        for start in range(len(transcript) - count, -1, -1):
            if digests[start] == first and digests[start + count - 1] == last:
                spans.append((start, start + count))
                break
    if not spans:
        return transcript, 0
    removed = {index for start, end in spans for index in range(start, end)}
    note_after = {end - 1: start for start, end in spans}
    result: list[ChatMessage] = []
    for index, message in enumerate(transcript):
        if index not in removed:
            result.append(message)
        if index in note_after and any(m.role != "system" for m in transcript[: note_after[index]]):
            result.append(ChatMessage(role="system", content=_REFUSED_NOTE))
    return result, len(removed)
