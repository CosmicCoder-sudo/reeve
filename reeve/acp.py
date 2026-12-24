"""ACP (Agent Client Protocol): the agent as an editor backend.

A line-delimited JSON-RPC 2.0 stdio loop — the editor (Zed et al.)
spawns `reeve acp` and speaks the protocol: `initialize`, `session/new`,
`session/prompt` (one turn, streamed), `session/cancel`. The agent emits
`session/update` notifications (agent_message_chunk, tool_call,
tool_call_update) and, for a dangerous action mid-turn, a
`session/request_permission` request with allow/deny options — the
editor renders the card, the reply resolves the guard. `allow_always`
is remembered per session in-process.

The wire logic lives in `AcpAgent.handle_message` (request → result,
notification → None), so the protocol is testable in-process; the
stdio runner only reads lines and prints responses. stdout carries
JSON-RPC only — logs go to stderr.
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

from reeve.config import Settings
from reeve.providers.base import ImagePart

PROTOCOL_VERSION = 1
AGENT_NAME = "reeve"

# stopReason enum (ACP): end_turn | max_tokens | max_turn_requests | refusal | cancelled
_TOOL_KINDS = {
    "read_file": "read", "list_files": "read", "search_files": "read",
    "memory_read": "read", "session_read": "read", "load_skill": "read",
    "write_file": "edit", "edit_file": "edit", "skill_manage": "edit",
    "search_files_dir": "search", "session_search": "search",
    "run_command": "execute", "execute_code": "execute", "delegate_task": "execute",
    "start_process": "execute", "kill_process": "execute",
    "web_search": "fetch", "web_fetch": "fetch",
}


class AcpAgent:
    """The protocol surface; the stdio runner feeds it lines."""

    def __init__(
        self,
        settings: Settings,
        *,
        provider_factory: Any = None,
        send: Callable[[dict], None] | None = None,
    ) -> None:
        self._settings = settings
        self._provider_factory = provider_factory  # tests inject FakeProvider here
        self._send = send or (lambda msg: None)
        self._sessions: dict[str, Any] = {}
        self._session_cwds: dict[str, Path] = {}
        self._session_lock = threading.Lock()
        self._perm_id = 0
        self._perm_lock = threading.Lock()
        self._perm_events: dict[int, tuple[threading.Event, dict]] = {}
        self._always_allowed: dict[str, set[str]] = {}  # session → tool names approved for good

    # -------------------------------------------------------- guard bridge

    def _confirm(self, session_id: str) -> Any:
        def confirm(question: str) -> bool:
            tool_name = question.split(":")[0].strip() or "действие"
            if tool_name in self._always_allowed.get(session_id, set()):
                return True
            with self._perm_lock:
                self._perm_id += 1
                request_id = self._perm_id
                event = threading.Event()
                self._perm_events[request_id] = (event, {})
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "options": [
                            {"optionId": "allow_once", "kind": "allow_once", "name": "Разрешить один раз"},
                            {"optionId": "allow_always", "kind": "allow_always", "name": "Разрешить всегда"},
                            {"optionId": "deny", "kind": "reject_once", "name": "Отказать"},
                        ],
                        "toolCall": {"title": question[:300]},
                    },
                }
            )
            event.wait(300)
            with self._perm_lock:
                outcome = self._perm_events.pop(request_id, (None, {"outcome": "deny"}))[1].get("outcome", "deny")
            if outcome == "allow_always":
                self._always_allowed.setdefault(session_id, set()).add(tool_name)
            return outcome in ("allow_once", "allow_always")

        return confirm

    # ------------------------------------------------------------- routing

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """One wire message in; the response (or None for notifications)."""
        method = msg.get("method")
        request_id = msg.get("id")
        params = msg.get("params") or {}
        if method is None and request_id is not None:
            # A RESPONSE to our outgoing request (a permission card): the
            # editor's answer rides under "result".
            self._resolve_permission(request_id, msg.get("result") or {})
            return None
        handler = {
            "initialize": self._initialize,
            "session/new": self._session_new,
            "session/prompt": self._session_prompt,
            "session/cancel": self._session_cancel,
            "session/list": self._sessions_list,
            "session/load": self._session_load,
            "session/set_model": self._session_set_model,
        }.get(method)
        if handler is None:
            if request_id is not None:
                return self._error(request_id, -32601, f"Неизвестный метод: {method}")
            return None
        result = handler(params, msg)
        if request_id is None:
            return None  # a notification's handler side-effects only
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _error(self, request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    # ------------------------------------------------------------- methods

    def _initialize(self, params: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentInfo": {"name": AGENT_NAME, "title": "Reeve"},
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": True},
                "sessionCapabilities": {
                    "list": {},
                    "resume": {},
                    "fork": {},
                    "close": {},
                },
            },
        }

    def _session_new(self, params: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
        cwd = str(params.get("cwd") or ".").strip() or "."
        session_id = uuid.uuid4().hex
        loop = self._build_loop(Path(cwd).expanduser(), session_id)
        # The client handle must equal the storage id: the row is created
        # under this very handle (the loop's permission/tool callbacks
        # already captured it), so session/list and session/load see the
        # session under the id this response returns.
        loop.materialize_session(request_id=session_id)
        with self._session_lock:
            self._sessions[session_id] = loop
            self._session_cwds[session_id] = Path(cwd)
        return {"sessionId": session_id}

    def _sessions_list(self, params: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
        """Recent sessions from storage: [{sessionId, cwd?, title?, updatedAt?}]."""
        from reeve.storage import Storage

        storage = Storage(self._settings.resolve_storage_path())
        try:
            rows = storage.recent_sessions(limit=30, include_archived=False)
        finally:
            storage.close()
        sessions = [
            {
                "sessionId": row["id"],
                "title": row.get("title") or f"Dialog {row['id'][:8]}",
                "updatedAt": row.get("created_at", ""),
                "cwd": row.get("workdir", ""),
            }
            for row in rows
        ]
        return {"sessions": sessions}

    def _session_load(self, params: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
        """Restore a past dialog: the transcript streams as session/update
        rows BEFORE the response (spec: the client sees the history first),
        then the session is live for further prompts."""
        from reeve.storage import Storage

        session_id = str(params.get("sessionId", ""))
        cwd = str(params.get("cwd") or ".").strip() or "."
        storage = Storage(self._settings.resolve_storage_path())
        try:
            if not storage.session_exists(session_id):
                return {"error": {"code": -32602, "message": f"Сессия «{session_id}» не найдена"}}
            transcript = storage.get_messages(session_id)
        finally:
            storage.close()
        if not transcript or transcript[0].role != "system":
            return {"error": {"code": -32602, "message": "Пустой транскрипт — восстановление невозможно"}}
        loop = self._build_loop(Path(cwd).expanduser(), session_id)
        from reeve.core.session_rules import repair_tool_batch

        loop.restore(repair_tool_batch(list(transcript)), session_id)
        with self._session_lock:
            self._sessions[session_id] = loop
            self._session_cwds[session_id] = Path(cwd)
        # Replay the history as session/update rows (spec: before the response).
        for message in transcript[1:]:  # skip the system prompt
            if message.role == "user":
                update_kind = "user_message_chunk"
            elif message.role == "assistant":
                update_kind = "agent_message_chunk"
            else:
                continue
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": update_kind,
                            "content": {"type": "text", "text": message.content or ""},
                        },
                    },
                }
            )
        return {"sessionId": session_id}

    def _session_set_model(self, params: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId", ""))
        model_id = str(params.get("modelId", "")).strip()
        loop = self._sessions.get(session_id)
        if loop is None:
            return {"error": {"code": -32602, "message": "Сессия не найдена"}}
        if not model_id:
            return {"error": {"code": -32602, "message": "modelId обязателен"}}
        from reeve.runtime import make_provider

        loop.set_provider(make_provider(self._settings, model=model_id))
        return {}

    def _available_commands(self, params: dict[str, Any], msg: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"name": "model", "description": "Show the current model"},
        ]

    def _session_cancel(self, params: dict[str, Any], msg: dict[str, Any]) -> None:
        loop = self._sessions.get(str(params.get("sessionId", "")))
        if loop is not None:
            loop.request_interrupt()

    def _resolve_permission(self, request_id: Any, params: dict[str, Any]) -> None:
        """The editor's reply to our request_permission: resolve the waiter.
        A cancelled card resolves as deny — silence never approves."""
        outcome_block = params.get("outcome") or {}
        outcome = outcome_block.get("optionId") or (
            "deny" if outcome_block.get("outcome") == "cancelled" else "deny"
        )
        with self._perm_lock:
            record = self._perm_events.get(request_id)
        if record is not None:
            # The outcome is written, not consumed: the waiting confirm
            # is the one true reader (it pops on wake-up).
            record[1]["outcome"] = str(outcome)
            record[0].set()

    def _session_prompt(self, params: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId", ""))
        loop = self._sessions.get(session_id)
        if loop is None:
            return {"stopReason": "refusal"}
        text, images = self._blocks_to_content(params.get("prompt") or [])
        if not text and not images:
            return {"stopReason": "end_turn"}

        def on_delta(delta: str) -> None:
            if delta:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": session_id,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": delta},
                            },
                        },
                    }
                )

        result = loop.run(text, images=images, stream=True, on_delta=on_delta)
        usage = result.usage
        return {
            "stopReason": "cancelled" if result.exit_reason == "interrupted" else "end_turn",
            "usage": {
                "inputTokens": usage.input_tokens,
                "outputTokens": usage.output_tokens,
                "totalTokens": usage.total_tokens,
            },
        }

    # ------------------------------------------------------------ internals

    def _blocks_to_content(self, blocks: list[dict[str, Any]]) -> tuple[str, list[ImagePart]]:
        texts: list[str] = []
        images: list[ImagePart] = []
        for block in blocks or []:
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text", "")))
            elif kind == "image":
                data = str(block.get("data", ""))
                mime = str(block.get("mimeType", "image/png"))
                try:
                    images.append(ImagePart(data=f"data:{mime};base64,{data}"))
                except Exception:  # noqa: BLE001 — a bad image is skipped, not fatal
                    continue
        return "\n".join(part for part in texts if part).strip(), images

    def _build_loop(self, workdir: Path, session_id: str):
        from reeve.approval import Mode
        from reeve.runtime import build_loop

        return build_loop(
            self._settings,
            Mode.INTERACTIVE,
            confirm=self._confirm(session_id),
            workdir=workdir,
            platform="server",
            on_tool_event=self._tool_event_emitter(session_id),
        )

    def _tool_event_emitter(self, session_id: str):
        """Loop tool events → tool_call + tool_call_update notifications."""

        def on_tool_event(name: str, args: Any, status: str, brief: str) -> None:
            tool_call_id = "tc-" + uuid.uuid4().hex[:12]
            kind = _TOOL_KINDS.get(name, "other")
            title = f"{name}: {brief[:120]}" if brief else name
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": tool_call_id,
                            "title": title,
                            "kind": kind,
                            "status": "pending",
                        },
                    },
                }
            )
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": tool_call_id,
                            "kind": kind,
                            "status": "completed" if status == "executed" else "failed",
                        },
                    },
                }
            )

        return on_tool_event

def run_acp_stdio(settings: Settings) -> None:
    """`reeve acp`: read line-JSON on stdin, print JSON-RPC on stdout."""
    agent = AcpAgent(settings, send=lambda msg: print(json.dumps(msg, ensure_ascii=False), flush=True))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "не-JSON строка"}}), flush=True)
            continue
        result = agent.handle_message(msg)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False), flush=True)
