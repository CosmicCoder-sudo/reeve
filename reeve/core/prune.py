"""Proactive transcript pruning: deterministic, no LLM, lossless.

Before a turn runs, old bulky tool results are replaced with one-line
stubs and deduplicated — the idea and the pass order come from a bigger
engine's context compressor. Everything is recoverable: each replaced
result is archived to `<storage dir>/pruned/<sha>.txt` *before* the
transcript changes (a failed archive leaves the message whole), and the
SQLite audit trail is never touched — only the live transcript, the same
contract as compression.

Hysteresis: if the estimated reclaim is below `min_reclaim_tokens` the
transcript is returned untouched (`prune_transcript` returns None) — the
prompt cache is worth more than a few hundred tokens. System prompt and
the recent tail (extended backwards to include whole tool-result groups)
are never pruned; the current turn is safe by construction because
pruning runs before any tool of the turn executes.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from reeve.providers.base import ChatMessage

PREVIEW_CHARS = 160
# Pressure-demote: one huge tool result inside the protected tail would
# defeat pruning wholesale (the tail is untouchable), so a result this
# big is demoted to a head/tail excerpt even inside the tail — its own
# reclaim dwarfs any hysteresis floor.
DEMOTE_MIN_CHARS = 50_000
_DEMOTE_EXCERPT = 600


@dataclass(frozen=True)
class PrunePolicy:
    """[context] prune_* settings; `trigger_tokens` 0 = feature off."""

    trigger_tokens: int = 0
    min_result_chars: int = 8000
    min_reclaim_tokens: int = 300
    keep_recent: int = 8
    chars_per_token: int = 4


def _stub(tool_name: str, original: str, archive_path: Path | None = None, duplicate_of: int | None = None) -> str:
    """One-line replacement for a pruned tool result."""
    lines = original.count("\n") + 1
    preview = " ".join(original[:PREVIEW_CHARS].split())
    tail = f"…; полный результат сохранён: {archive_path}" if archive_path else ""
    if duplicate_of is not None:
        return (
            f"[{tool_name}] дубликат результата (идентичен сообщению #{duplicate_of}); "
            f"{lines} строк; первые {PREVIEW_CHARS}: {preview}{tail}"
        )
    return f"[{tool_name}] выполнен, {lines} строк; первые {PREVIEW_CHARS}: {preview}{tail}"


def _demote_stub(tool_name: str, original: str, archive_path: Path) -> str:
    """Head/tail excerpt replacing a tail-pressuring result."""
    lines = original.count("\n") + 1
    head = original[:_DEMOTE_EXCERPT].rstrip()
    foot = original[-_DEMOTE_EXCERPT:].rstrip()
    return (
        f"[{tool_name}] выполнен, {lines} строк — результат давит на контекст и сокращён "
        f"до выдержки (начало и конец по {_DEMOTE_EXCERPT} символов); "
        f"полный результат сохранён: {archive_path}\n"
        f"--- начало ---\n{head}\n…\n--- конец ---\n{foot}"
    )


def _protected_boundary(messages: list[ChatMessage], keep_recent: int) -> int:
    """Index where the unprotected zone begins, pulled back so a tool-result
    group (assistant with tool_calls + its tool messages) stays whole.
    When the tail covers everything but the system prompt, nothing is prunable."""
    boundary = len(messages) - keep_recent
    if boundary < 1:
        return len(messages)  # everything but the system prompt is tail
    while boundary > 1 and messages[boundary].role == "tool":
        boundary -= 1
    if boundary > 1 and messages[boundary - 1].role == "assistant":
        boundary -= 1  # the assistant message that owns the tool group
    return boundary


def _tool_names(messages: list[ChatMessage]) -> dict[str, str]:
    """tool_call_id → tool name, from the assistant messages that issued calls."""
    names: dict[str, str] = {}
    for message in messages:
        for call in message.tool_calls or []:
            names[call.id] = call.name
    return names


def _estimate_tokens(messages: list[ChatMessage], chars_per_token: int) -> int:
    total = 0
    for message in messages:
        total += len(message.content or "")
        for call in message.tool_calls or []:
            total += len(str(call.arguments))
    return total // max(chars_per_token, 1)


def prune_transcript(
    messages: list[ChatMessage],
    policy: PrunePolicy,
    archive_dir: Path,
) -> list[ChatMessage] | None:
    """Prune old/duplicate tool results; None when there is nothing to do.

    Returns a new list (the input is never mutated) or None when the
    trigger is off, the transcript is small, or the reclaim estimate is
    below the hysteresis floor.
    """
    if policy.trigger_tokens <= 0:
        return None
    if _estimate_tokens(messages, policy.chars_per_token) <= policy.trigger_tokens:
        return None

    boundary = _protected_boundary(messages, policy.keep_recent)
    names = _tool_names(messages)

    changed = False
    demoted_tail = False
    result: list[ChatMessage] = []
    seen_results: dict[str, int] = {}  # tool content → index in the result list
    reclaimed_chars = 0

    for index, message in enumerate(messages):
        is_tool = message.role == "tool"
        protected = index >= boundary  # the tail (recent) is never pruned
        content = message.content or ""
        if not is_tool or not content:
            result.append(message)
            continue
        tool_name = names.get(message.tool_call_id or "", "tool")

        # Pressure pass: a huge result inside the tail is demoted to an
        # excerpt (archived first), whatever zone it sits in — otherwise
        # one giant read would shield itself inside the protected tail.
        if len(content) >= DEMOTE_MIN_CHARS:
            archive_path = _archive(archive_dir, content)
            if archive_path is not None:
                stub = _demote_stub(tool_name, content, archive_path)
                result.append(ChatMessage(role="tool", content=stub, tool_call_id=message.tool_call_id))
                reclaimed_chars += len(content) - len(stub)
                changed = True
                demoted_tail = demoted_tail or protected
                continue
        if protected:
            result.append(message)
            continue

        # Pass 1: byte-identical results collapse onto the first occurrence.
        if content in seen_results:
            stub = _stub(tool_name, content, None, duplicate_of=seen_results[content])
            result.append(ChatMessage(role="tool", content=stub, tool_call_id=message.tool_call_id))
            reclaimed_chars += len(content) - len(stub)
            changed = True
            continue
        seen_results[content] = len(result)

        # Pass 2: bulky old results become stubs with the original archived.
        if len(content) < policy.min_result_chars:
            result.append(message)
            continue
        archive_path = _archive(archive_dir, content)
        if archive_path is None:
            result.append(message)  # failed to archive — leave the message whole
            continue
        stub = _stub(tool_name, content, archive_path)
        result.append(ChatMessage(role="tool", content=stub, tool_call_id=message.tool_call_id))
        reclaimed_chars += len(content) - len(stub)
        changed = True

    if not changed:
        return None
    if not demoted_tail and reclaimed_chars // max(policy.chars_per_token, 1) < policy.min_reclaim_tokens:
        return None  # hysteresis: not worth breaking the prompt cache
    return result


def _archive(archive_dir: Path, content: str) -> Path | None:
    """Write the original to pruned/<sha>.txt; None (leave message) on failure."""
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        path = archive_dir / f"{digest}.txt"
        if not path.exists():
            path.write_text(content, encoding="utf-8")
        return path
    except OSError:
        return None
