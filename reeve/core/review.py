"""Post-turn self-review: memory consolidation without touching the dialog.

After a completed turn a daemon thread asks the (aux, else main) model
one question over a capped transcript: «какой долговечный факт стоит
запомнить?» The answer must be strict JSON with memory operations
(the same add/patch/remove the memory_write tool takes); they go
through the same MemoryFileStore policy (budget, duplicate skip,
injection scan) and land in MEMORY.md. The spend is recorded as its
own turn row on the session, so `reeve stats` stays honest; the live
transcript and the owner's dialog are untouched.

Opt-in: [memory] self_review = true. Failures are silent — a failed
review must never surface as a turn error.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from reeve.providers.base import Usage

_REVIEW_SYSTEM = (
    "Ты — архивариус диалога. Твоя единственная задача: решить, какой "
    "ДОЛГОВЕЧНЫЙ факт из разговора стоит сохранить в память ассистента "
    "(вкусы владельца, имена, проекты, договорённости, стабильные факты "
    "о его окружении). Одноразовые детали задачи не сохраняются. "
    "Ответь СТРОГО JSON без пояснений:\n"
    "{\"operations\": [{\"op\": \"add\", \"text\": \"факт одной строкой\"}]}\n"
    "Если сохранять нечего — {\"operations\": []}. Максимум 3 операции."
)
_MAX_TRANSCRIPT_CHARS = 12000
_MAX_OPS = 3


def _transcript_text(transcript: list[Any], last_turn_chars: int = _MAX_TRANSCRIPT_CHARS) -> str:
    """The conversation serialized oldest→newest, capped from the tail
    (the freshest context matters most for «что запомнить»)."""
    rows: list[str] = []
    total = 0
    for message in reversed(transcript):
        if message.role not in ("user", "assistant"):
            continue
        if message.role == "assistant" and message.tool_calls:
            continue
        text = (message.content or "").strip()
        if not text:
            continue
        prefix = "владелец" if message.role == "user" else "ассистент"
        row = f"{prefix}: {text[:2000]}"
        rows.append(row)
        total += len(row) + 1
        if total >= last_turn_chars:
            break
    return "\n".join(reversed(rows))


def parse_review_operations(response_text: str) -> list[dict[str, str]]:
    """Strict-parse the model's JSON; anything else → no operations."""
    text = (response_text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return []
    operations = data.get("operations") if isinstance(data, dict) else None
    if not isinstance(operations, list):
        return []
    cleaned: list[dict[str, str]] = []
    for operation in operations[:_MAX_OPS]:
        if not isinstance(operation, dict) or str(operation.get("op", "")) != "add":
            continue  # the review only ever adds; patch/remove stay the owner's tools
        text_value = str(operation.get("text", "")).strip()
        if text_value:
            cleaned.append({"op": "add", "text": text_value[:500]})
    return cleaned


def review_turn(settings: Any, storage: Any, session_id: str, transcript: list[Any]) -> None:
    """One self-review pass (runs on a daemon thread). Silent on any
    failure; the spend lands as its own turn row on the session."""
    from reeve.storage import TurnRecord
    from reeve.tools.memory import memory_file
    from reeve.tools.memory_store import MemoryFileStore, MemoryPolicyError

    conversation = _transcript_text(transcript)
    if not conversation:
        return
    response = _ask_reviewer(settings, conversation)
    if response is None:
        return
    answer, usage = response
    operations = parse_review_operations(answer)
    try:
        path = memory_file(settings.resolve_memory_dir(), "memory")
        store = MemoryFileStore(path)
        if operations:
            content = store.apply_batch(operations)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    except (MemoryPolicyError, OSError, ValueError):
        pass  # the policy refused (budget/drift/injection) — stay silent
    # Token truth: the review's spend is its own row on the session.
    try:
        usage = usage or Usage()
        storage.add_turn(session_id, TurnRecord(
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens, api_calls=1, completed=True,
            exit_reason="self_review", seconds=0.0,
        ))
    except Exception:  # noqa: BLE001 — accounting must not crash the daemon
        pass


def _ask_reviewer(settings: Any, conversation: str):
    """One completion via the aux provider (cheaper) or the main one.
    None when neither is configured or the call failed."""
    try:
        from reeve.providers.base import ChatMessage
        from reeve.providers.openai_compat import OpenAICompatProvider
        from reeve.runtime import make_aux_provider

        provider = make_aux_provider(settings)
        if provider is None:
            provider = OpenAICompatProvider(
                base_url=settings.base_url, api_key=settings.api_key, model=settings.model,
            )
        response = provider.complete([
            ChatMessage(role="system", content=_REVIEW_SYSTEM),
            ChatMessage(role="user", content=f"Диалог:\n\n{conversation}\n\nЧто сохранить?"),
        ])
        return (response.message.content or ""), response.usage
    except Exception:  # noqa: BLE001 — the review is best-effort by design
        return None


_reviews_lock = threading.Lock()
_reviews: list[threading.Thread] = []


def join_reviews(timeout: float = 10.0) -> None:
    """Wait for in-flight reviews (called when the process is about to
    exit — a daemon thread dies with it, mid-API-call)."""
    deadline = time.monotonic() + timeout
    with _reviews_lock:
        threads = list(_reviews)
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
    with _reviews_lock:
        _reviews[:] = [t for t in _reviews if t.is_alive()]


def spawn_review(settings: Any, storage: Any, session_id: str, transcript: list[Any]) -> None:
    """The loop's fire-and-forget entry: daemon thread, copy-on-entry."""
    if not getattr(settings.config.memory, "self_review", False):
        return
    if not session_id:
        return
    snapshot = list(transcript)
    thread = threading.Thread(
        target=review_turn, args=(settings, storage, session_id, snapshot),
        name="reeve-self-review", daemon=True,
    )
    with _reviews_lock:
        _reviews.append(thread)
    thread.start()
