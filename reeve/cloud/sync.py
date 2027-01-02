"""Push-only sync engine: collect local rows incrementally, POST them
to the platform. The cloud is a mirror — nothing is pulled, nothing is
deleted locally, and the platform upserts by stable keys, so a repeated
push of the same rows changes nothing.

Cursors (SyncCursors): each table is read by autoincrement rowid — only
rows above the stored cursor are collected, then the cursor moves to
the last collected rowid. Notes are files, not tables: pushed when the
content hash differs from the stored one. A run is idempotent end to
end: re-collected rows are harmless.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from reeve.cloud.client import CloudClient, CloudError
from reeve.cloud.credentials import CloudCredentials, SyncCursors
from reeve.storage import Storage

BATCH_ROWS = 5000  # per table per pass
MAX_PASSES = 5  # a pass per batch window; converge within one run

NOTE_FILES: dict[str, str] = {"memory": "MEMORY.md", "user": "USER.md"}


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SyncEngine:
    """Collects from one Storage + memory dir, pushes via one CloudClient.

    The engine never saves credentials itself: the caller persists the
    cursors it receives back only after an acknowledged push."""

    def __init__(self, storage: Storage, memory_dir: Path, client: CloudClient) -> None:
        self._storage = storage
        self._memory_dir = Path(memory_dir)
        self._client = client

    # ----------------------------------------------------------- collectors

    def collect(self, cursors: SyncCursors) -> tuple[dict[str, Any], SyncCursors]:
        """One pass: rows above the cursors + changed notes. Returns the
        payload (non-empty collections only) and the cursors to save
        after the platform acknowledges it."""
        sessions = self._collect_sessions(cursors.sessions)
        messages = self._collect_messages(cursors.messages)
        tool_events = self._collect_tool_events(cursors.tool_events)
        turns = self._collect_turns(cursors.turns)
        notes, new_note_hashes = self._collect_notes(cursors.notes)

        new_cursors = SyncCursors(
            sessions=sessions[-1]["rowid"] if sessions else cursors.sessions,
            messages=messages[-1]["rowid"] if messages else cursors.messages,
            tool_events=tool_events[-1]["rowid"] if tool_events else cursors.tool_events,
            turns=turns[-1]["rowid"] if turns else cursors.turns,
            notes=new_note_hashes,
        )
        payload: dict[str, Any] = {}
        if sessions:
            payload["sessions"] = [self._session_row(row) for row in sessions]
        if messages:
            payload["messages"] = [self._message_row(row) for row in messages]
        if tool_events:
            payload["toolEvents"] = [self._tool_event_row(row) for row in tool_events]
        if turns:
            payload["turns"] = [self._turn_row(row) for row in turns]
        if notes:
            payload["notes"] = notes
        return payload, new_cursors

    def _collect_sessions(self, cursor: int) -> list[dict[str, Any]]:
        return self._storage.rows_since("sessions", cursor, limit=BATCH_ROWS)

    def _collect_messages(self, cursor: int) -> list[dict[str, Any]]:
        return self._storage.rows_since("messages", cursor, limit=BATCH_ROWS)

    def _collect_tool_events(self, cursor: int) -> list[dict[str, Any]]:
        return self._storage.rows_since("tool_events", cursor, limit=BATCH_ROWS)

    def _collect_turns(self, cursor: int) -> list[dict[str, Any]]:
        return self._storage.rows_since("turns", cursor, limit=BATCH_ROWS)

    def _collect_notes(self, stored_hashes: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
        notes: list[dict[str, Any]] = []
        new_hashes = dict(stored_hashes)
        for kind, filename in NOTE_FILES.items():
            path = self._memory_dir / filename
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                continue  # no file yet — nothing to mirror
            digest = _content_hash(content)
            if stored_hashes.get(kind) != digest:
                notes.append({"kind": kind, "content": content, "hash": digest})
                new_hashes[kind] = digest
        return notes, new_hashes

    # ------------------------------------------------------------ row shapes

    def _session_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "localId": row["id"],
            "createdAt": row["created_at"],
            "mode": row["mode"],
            "workdir": row["workdir"],
            "model": row["model"],
            "provider": row["provider"],
            "title": row["title"],
            "pinned": bool(row["pinned"]),
            "archived": bool(row["archived"]),
        }

    def _message_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "sessionKey": row["session_id"],
            "seq": int(row["seq"]),
            "role": row["role"],
            "content": row["content"],
            "toolCalls": row["tool_calls"],
            "toolCallId": row["tool_call_id"],
            "createdAt": row["created_at"],
        }

    def _tool_event_row(self, row: dict[str, Any]) -> dict[str, Any]:
        arguments = row.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                pass  # send as-is; the platform keeps it verbatim
        return {
            "localId": int(row["rowid"]),
            "sessionKey": row["session_id"],
            "toolName": row["tool_name"],
            "arguments": arguments,
            "result": row["result"],
            "status": row["status"],
            "createdAt": row["created_at"],
            "durationMs": row.get("duration_ms"),
            "outputBytes": row.get("output_bytes"),
        }

    def _turn_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "localId": int(row["rowid"]),
            "sessionKey": row["session_id"],
            "inputTokens": int(row["input_tokens"]),
            "outputTokens": int(row["output_tokens"]),
            "totalTokens": int(row["total_tokens"]),
            "apiCalls": int(row["api_calls"]),
            "completed": bool(row["completed"]),
            "exitReason": row["exit_reason"],
            "seconds": float(row["seconds"]),
            "createdAt": row["created_at"],
        }

    # ------------------------------------------------------------------ run

    def run(self, cursors: SyncCursors) -> dict[str, Any]:
        """Collect + push until quiet (bounded by MAX_PASSES). The cursors
        advance only after an acknowledged push; a failure leaves them
        untouched (the next run re-reads the same window — upserts make
        that harmless).

        Returns {skipped, accepted, cursors}: the CLI renders accepted
        counts, the caller persists `cursors` into its credentials."""
        accepted: dict[str, int] = {}
        pushed = False
        for _ in range(MAX_PASSES):
            payload, new_cursors = self.collect(cursors)
            if not payload:
                break
            answer = self._client.sync(payload)
            counts = answer.get("accepted") if isinstance(answer.get("accepted"), dict) else {}
            for name, value in counts.items():
                accepted[name] = accepted.get(name, 0) + int(value or 0)
            cursors = new_cursors
            pushed = True
        return {"skipped": not pushed, "accepted": accepted, "cursors": cursors}


def sync_once(
    settings: Any,
    creds: CloudCredentials,
    *,
    client: CloudClient | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """One full sync cycle: open storage, collect, push, then persist
    the advanced cursors and last_sync_at into the credentials file.
    The injected client/transport is the test seam (no network)."""
    if not creds.linked:
        raise CloudError("Нет привязки к платформе — сначала выполните `reeve cloud login`.")
    own_client = client or CloudClient(creds.api_url, creds.device_token, transport=transport)
    storage = Storage(settings.resolve_storage_path())
    try:
        engine = SyncEngine(storage, settings.resolve_memory_dir(), own_client)
        result = engine.run(creds.cursors)
        creds.cursors = result["cursors"]
        creds.last_sync_at = _utc_now()
        return result
    finally:
        storage.close()
        if client is None:
            own_client.close()
