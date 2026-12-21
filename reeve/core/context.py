"""Context compression: keep long dialogs inside the token budget.

Concepts (idea level, from compression practices of local agent runtimes):
the system prompt and the recent tail are never touched; old tool outputs
are pruned first (no LLM needed); the remaining middle is summarized with
a single model call; a previous summary is fed back so it gets UPDATED,
not regenerated. The full audit trail stays in SQLite — compression
rewrites only the live transcript.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from reeve.providers.base import ChatMessage, ProviderClient, Usage

SUMMARY_MARKER = "[Сводка предыдущей части диалога]"
_TOOL_PRUNE_MARKER = "[Результат инструмента опущен для экономии контекста]"
_TOOL_PRUNE_LIMIT = 500
_MESSAGE_CAP = 2000
_TOTAL_CAP = 40_000

_COMPRESSOR_SYSTEM = (
    "Ты сжимаешь историю диалога для ИИ-агента. Кратко и структурно по-русски, "
    "до 400 слов: цель диалога; ключевые решения и факты; важные файлы и пути; "
    "незавершённые шаги. Только суть, ничего не выдумывай."
)


class ContextConfig(BaseModel):
    """When and how aggressively long dialogs get compressed."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    threshold_tokens: int = Field(default=6000, ge=500)
    keep_recent: int = Field(default=8, ge=2)
    chars_per_token: int = Field(default=4, ge=1)


@dataclass
class CompressionOutcome:
    """Result of a compression pass."""

    transcript: list[ChatMessage]
    summary_message: ChatMessage  # the message to persist for audit
    usage: Usage
    calls: int


@dataclass
class CompressionPolicy:
    """Threshold-based transcript compression policy."""

    threshold_tokens: int = 6000
    keep_recent: int = 8
    chars_per_token: int = 4
    enabled: bool = True

    def estimate_tokens(self, transcript: list[ChatMessage]) -> int:
        """Rough token estimate: characters divided by chars_per_token."""
        chars = 0
        for message in transcript:
            chars += len(message.content or "")
            if message.tool_calls:
                chars += len(json.dumps(
                    [call.model_dump() for call in message.tool_calls], ensure_ascii=False
                ))
        return chars // self.chars_per_token

    def maybe_compress(
        self, transcript: list[ChatMessage], provider: ProviderClient
    ) -> CompressionOutcome | None:
        """Compress the transcript middle if the estimate exceeds the threshold.

        Returns None when compression is disabled, unnecessary or impossible
        (nothing to compress yet).
        """
        if not self.enabled:
            return None
        if self.estimate_tokens(transcript) <= self.threshold_tokens:
            return None
        if len(transcript) < 2:
            return None
        system, body = transcript[0], transcript[1:]
        if len(body) <= self.keep_recent:
            return None
        tail_start = len(body) - self.keep_recent
        # The tail must not start inside a tool chain: an orphan `tool`
        # result without its assistant(tool_calls) makes the whole request
        # invalid (the API rejects it with 400 — the session dies). Walk
        # the boundary back until a chain root (user or assistant) opens
        # the kept window.
        while tail_start > 0 and body[tail_start].role == "tool":
            tail_start -= 1
        tail = body[tail_start:]
        middle = body[:tail_start]
        if not middle:
            return None

        serialized = _serialize_middle(middle)
        previous = next(
            (m.content for m in body if m.content and m.content.startswith(SUMMARY_MARKER)),
            None,
        )
        user_prompt = f"{previous}\n\n" if previous else ""
        user_prompt += f"Диалог для сжатия:\n\n{serialized}"

        response = provider.complete(
            [
                ChatMessage(role="system", content=_COMPRESSOR_SYSTEM),
                ChatMessage(role="user", content=user_prompt[: _TOTAL_CAP]),
            ]
        )
        summary_text = (response.message.content or "").strip() or "Сводка недоступна."
        summary_message = ChatMessage(role="user", content=f"{SUMMARY_MARKER}\n{summary_text}")
        new_transcript = [system, summary_message] + tail
        return CompressionOutcome(
            transcript=new_transcript,
            summary_message=summary_message,
            usage=response.usage,
            calls=1,
        )


def _serialize_middle(middle: list[ChatMessage]) -> str:
    """Render the middle chunk as bounded text for the summarizer."""
    parts: list[str] = []
    total = 0
    for message in middle:
        content = message.content or ""
        if message.role == "tool" and len(content) > _TOOL_PRUNE_LIMIT:
            content = _TOOL_PRUNE_MARKER
        if len(content) > _MESSAGE_CAP:
            content = content[:_MESSAGE_CAP] + "…"
        if message.tool_calls:
            calls = ", ".join(call.name for call in message.tool_calls)
            content = f"{content} [вызовы инструментов: {calls}]".strip()
        parts.append(f"[{message.role}] {content}")
        total += len(parts[-1])
        if total >= _TOTAL_CAP:
            parts.append("…(диалог обрезан — слишком длинный)")
            break
    return "\n".join(parts)
