"""Local JSON-RPC server for desktop clients (M3).

JSON-RPC 2.0 over HTTP on a single endpoint (POST /rpc), stdlib
ThreadingHTTPServer — no extra dependencies. Binds to localhost by
default; an optional `[server] token` gates it with a Bearer header.

The desktop client IS present but cannot press y/N in a terminal, so the
guard runs in interactive mode with a deny-all confirm: risky actions are
refused with the usual explanation to the model. Writes inside the
working folder stay free, as everywhere.

Methods:
  ping                     → {version, model, provider, workdir}
  chat.send                → {reply, session_id, usage, completed, exit_reason}
  chat.send (stream=true)  → {turn_id, stream} — worker starts, watch chat.poll
  chat.poll                → {status: running|done|error, text, events, session_id, usage, …}
  sessions.search          → full-text hits over past sessions
  sessions.list            → recent sessions (pinned first, with title)
  sessions.messages        → recent messages of one session (with seq)
  sessions.fork            → copy a session prefix into a new session
  sessions.rename          → set the task title
  sessions.pin             → pin/unpin the task in the listing
  sessions.restart         → re-run the last owner's message in a fork
  sessions.archive         → hide a session from the task list / restore it
  chat.new                 → fresh dialog: new loop, clean context
  chat.mode                → guard policy: strict | ask | allow
  chat.model               → switch the dialog's model
  models.list              → models for the menu + the current one
  chat.approve             → the owner's answer to a guard question
  projects.list/add/remove → named folders the owner works in
  usage.summary            → token totals for one session
"""

from __future__ import annotations

import base64
import itertools
import json
import threading
import time
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from reeve import __version__
from reeve import desk
from reeve.approval import Mode
from reeve.config import Settings
from reeve import runtime
from reeve.runtime import build_loop

JSON_PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
SERVER_ERROR = -32000


class SessionRegistry:
    """One AgentLoop per client session, serialized per session.

    The loop's real session id materializes on its first run, so the
    registry aliases it afterwards: continuing with the returned
    session_id reaches the same loop.
    """

    def __init__(self, settings: Settings, storage: Any) -> None:
        self._settings = settings
        self._storage = storage
        self._loops: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._boxes: dict[int, dict[str, Any]] = {}  # id(loop) → events box
        self._registry_lock = threading.Lock()
        self._default_mode = "strict"  # guard policy for loops built later
        self._default_model: str | None = None  # model override for loops built later
        self._approvals: dict[str, dict[str, Any]] = {}  # approval_id → record

    def _ensure_title(self, session_id: str, text: str) -> None:
        """A brand-new session gets its task title from the first message."""
        if not text.strip() or self._storage.session_title(session_id):
            return
        title = " ".join(text.split())[:60]
        if title:
            self._storage.rename_session(session_id, title)

    def send(self, text: str, session_id: str | None, workdir: str | None = None,
             approval_sink: dict[str, Any] | None = None) -> dict[str, Any]:
        loop, lock = self._get(session_id, workdir)
        box = self._boxes[id(loop)]
        with lock:
            box["events"] = []
            box["sink"] = approval_sink
            box["t0"] = time.monotonic()
            result = loop.run(text)
            self._alias(loop, lock)
        payload = self._result_dict(loop, result)
        payload["events"] = box["events"]
        self._ensure_title(result.session_id, text)
        payload["last_seq"] = self._storage.last_seq(result.session_id)
        return payload

    def stream(
        self,
        text: str,
        session_id: str | None,
        on_delta: Any,
        events: list[dict[str, Any]] | None = None,
        workdir: str | None = None,
        approval_sink: dict[str, Any] | None = None,
        reasoning_parts: list[str] | None = None,
    ) -> dict[str, Any]:
        """Like send(), but the model answers with deltas; runs in a worker.

        `events` is the caller's live list: tool events land in it while
        the turn runs, so a poller sees the activity as it happens.
        """
        loop, lock = self._get(session_id, workdir)
        box = self._boxes[id(loop)]
        with lock:
            box["events"] = events if events is not None else []
            box["sink"] = approval_sink
            box["t0"] = time.monotonic()
            result = loop.run(
                text, stream=True, on_delta=on_delta,
                on_reasoning=(lambda piece: reasoning_parts.append(piece)) if reasoning_parts is not None else None,
            )
            self._alias(loop, lock)
        payload = self._result_dict(loop, result)
        payload["events"] = box["events"]
        self._ensure_title(result.session_id, text)
        payload["last_seq"] = self._storage.last_seq(result.session_id)
        return payload

    def _alias(self, loop: Any, lock: Any) -> None:
        real = loop.session_id
        if real and real not in self._loops:
            # Alias the actual session id to the same loop and lock.
            self._loops[real] = loop
            self._locks[real] = lock

    @staticmethod
    def _result_dict(loop: Any, result: Any) -> dict[str, Any]:
        return {
            "reply": result.final_text,
            "session_id": result.session_id,
            "completed": result.completed,
            "exit_reason": result.exit_reason,
            # The provider error text (a 400, a timeout) — without it the
            # client only sees "provider_error" and cannot tell why.
            "error": result.error,
            "usage": {
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
                "total_tokens": result.usage.total_tokens,
            },
        }

    def _build(self, workdir: str | None = None) -> tuple[Any, dict[str, Any]]:
        """A fresh interactive loop with its events box and guard policy.

        The approval gate itself is never disabled — every risky action still
        passes it; the mode only decides how `confirm` answers: 'strict'
        denies with an explanation, 'ask' shows the question to the owner
        (chat.approve), 'allow' answers yes on the owner's behalf.
        """
        box: dict[str, Any] = {"events": [], "t0": 0.0, "mode": self._default_mode, "sink": None}

        def on_tool_event(name: str, args: Any, status: str, brief: str) -> None:
            # What it is DOING, from the arguments: «path: заметка.txt» —
            # the result's first line would show the answer, not the action.
            doing = ", ".join(
                f"{key}: {str(value)[:40]}" for key, value in args.items() if isinstance(value, str)
            )
            event = {
                "tool": name,
                "status": status,
                "at": round(time.monotonic() - box["t0"], 1),
                "brief": doing[:120],
                # Full result for the expandable row details (bounded).
                "result": brief[:2000],
            }
            # File stats for the task-window rows (reference-core style +N -M): counted
            # from the arguments — the visual approximation, honest enough for
            # the feed; the authoritative content lives in undo/journal.
            if name in ("write_file", "edit_file") and isinstance(args, dict):
                path = str(args.get("path", ""))[:200]
                if path:
                    event["path"] = path
                    if name == "write_file":
                        event["added"] = len(str(args.get("content", "")).splitlines())
                        event["removed"] = 0
                    else:
                        event["added"] = len(str(args.get("new_string", "")).splitlines())
                        event["removed"] = len(str(args.get("old_string", "")).splitlines())
            box["events"].append(event)

        def confirm(question: str) -> bool:
            mode = box["mode"]
            if mode == "allow":
                return True  # the owner opted in per dialog; the gate still logged it
            if mode != "ask":
                return False
            approval_id = uuid.uuid4().hex[:8]
            event = threading.Event()
            record = {"id": approval_id, "event": event, "answer": False}
            self._approvals[approval_id] = record
            if box["sink"] is not None:
                box["sink"]["pending"] = {"id": approval_id, "question": question}
            try:
                # The owner has 5 minutes to decide; silence means no.
                event.wait(300)
            finally:
                if box["sink"] is not None:
                    box["sink"]["pending"] = None
                self._approvals.pop(approval_id, None)
            return record["answer"]

        loop = build_loop(
            self._settings,
            Mode.INTERACTIVE,
            confirm=confirm,
            on_tool_event=on_tool_event,
            workdir=Path(workdir) if workdir else None,
            platform="server",
            # No clarify UI yet: ask_owner honestly reports unavailability.
            ask=None,
        )
        if self._default_model:
            loop.set_provider(runtime.make_provider(self._settings, model=self._default_model))
        return loop, box

    def peek_loop(self, session_id: str | None, workdir: str | None = None):
        """The loop a turn would run on (created if missing) — for interrupts."""
        loop, _lock = self._get(session_id, workdir)
        return loop

    def _get(self, session_id: str | None, workdir: str | None = None):
        with self._registry_lock:
            # A new session bound to a folder: cache by folder until the first
            # turn materializes the real session id.
            key = session_id or (f"new:{workdir}" if workdir else "default")
            if key not in self._loops:
                # Desktop cannot press y/N: risky actions are auto-denied.
                loop, box = self._build(workdir)
                self._loops[key] = loop
                self._locks[key] = threading.Lock()
                self._boxes[id(loop)] = box
            return self._loops[key], self._locks[key]

    def set_mode(self, session_id: str | None, mode: str) -> str:
        """Guard policy: 'strict' | 'ask' | 'allow'. For a known session it
        flips its loop's box; otherwise it becomes the default for new ones."""
        if mode not in ("strict", "ask", "allow"):
            raise ValueError(f"Неизвестный режим стража: {mode}")
        if session_id and session_id in self._loops:
            self._boxes[id(self._loops[session_id])]["mode"] = mode
        else:
            self._default_mode = mode
            # Fresh dialogs reuse the ambient default loop — apply the choice
            # to it immediately, so the switch never lags one turn behind.
            if "default" in self._loops:
                self._boxes[id(self._loops["default"])]["mode"] = mode
        return mode

    def set_model(self, session_id: str | None, model: str) -> str:
        """Switch the dialog's model mid-conversation (or the default for
        fresh dialogs, applied to the ambient loop immediately)."""
        if not model.strip():
            raise ValueError("Имя модели пустое")
        model = model.strip()
        if session_id and session_id in self._loops:
            self._loops[session_id].set_provider(runtime.make_provider(self._settings, model=model))
        else:
            self._default_model = model
            if "default" in self._loops:
                self._loops["default"].set_provider(runtime.make_provider(self._settings, model=model))
        return model

    def current_mode(self) -> str:
        """Guard policy of the ambient loop (for UI sync after reloads)."""
        if "default" in self._loops:
            return self._boxes[id(self._loops["default"])].get("mode", "strict")
        return self._default_mode

    def current_model(self, session_id: str | None = None) -> str:
        """The model of the session's loop (or the configured default)."""
        if session_id and session_id in self._loops:
            return self._loops[session_id].provider.model
        return self._default_model or self._settings.model

    def answer_approval(self, approval_id: str, approved: bool) -> None:
        record = self._approvals.get(approval_id)
        if record is None:
            raise ValueError(f"Подтверждение «{approval_id}» не найдено или уже решено")
        record["answer"] = approved
        record["event"].set()

    def new_session(self, workdir: str | None = None) -> str:
        """A genuinely fresh dialog: new loop, new session, clean context.

        «Новый диалог» in the desktop must NOT fall back into the ambient
        loop — a runaway turn there would poison every following request
        with its giant context. Returns the routing key (materializes into
        the real session id after the first turn).
        """
        key = "dialog-" + uuid.uuid4().hex[:8]
        loop, box = self._build(workdir)
        with self._registry_lock:
            self._loops[key] = loop
            self._locks[key] = threading.Lock()
            self._boxes[id(loop)] = box
        return key

    def fork(self, transcript: list[Any], new_session_id: str) -> Any:
        """A loop that continues a forked session (restored transcript)."""
        loop, box = self._build()
        loop.restore(transcript, new_session_id)
        with self._registry_lock:
            self._loops[new_session_id] = loop
            self._locks[new_session_id] = threading.Lock()
            self._boxes[id(loop)] = box
        return loop


class TurnRunner:
    """Background streaming turns with a poll-friendly state dict.

    `chat.send(stream=true)` starts a worker thread (one per turn, the
    per-session lock still serializes same-session turns) and returns a
    turn_id; the client watches the accumulated text via `chat.poll`.
    """

    MAX_TURNS = 100
    _ids = itertools.count(1)

    def __init__(self, sessions: SessionRegistry) -> None:
        self._sessions = sessions
        self._turns: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start(self, text: str, session_id: str | None, workdir: str | None = None) -> str:
        turn_id = f"turn-{next(self._ids)}"
        # Resolve the loop NOW (not in the worker) so interrupts have a
        # handle to cooperate with while the turn runs.
        loop = self._sessions.peek_loop(session_id, workdir)
        with self._lock:
            self._turns[turn_id] = {
                "status": "running",
                "session_id": session_id,
                "text": "",
                "events": [],  # the live list tool events are appended to
                "approval_sink": {},  # the live pending guard approval, if any
                "reasoning_parts": [],  # the live model-thought stream
                "completed": None,
                "exit_reason": None,
                "usage": None,
                "error": None,
                "loop": loop,
            }
            self._prune_locked()
        threading.Thread(target=self._run, args=(turn_id, text, session_id, workdir), daemon=True).start()
        return turn_id

    def poll(self, turn_id: str) -> dict[str, Any]:
        with self._lock:
            if turn_id not in self._turns:
                raise InvalidParams(f"Неизвестный поворот: {turn_id}")
            # The loop object stays server-side (for interrupts) and never
            # reaches the JSON-RPC response — it is not serializable.
            state = {k: v for k, v in self._turns[turn_id].items() if k != "loop"}
        # The live plan (todo) rides outside the snapshot: fresh on every poll.
        loop = self._turns[turn_id].get("loop")
        if loop is not None and getattr(loop, "todos", None) is not None and not loop.todos.is_empty():
            state["todos"] = loop.todos.render()
        else:
            state["todos"] = None
        state["text_parts"] = list(getattr(loop, "text_parts", []) or [])
        return state

    def running_session_ids(self) -> set[str]:
        """Session ids whose turns are executing right now (for the UI)."""
        with self._lock:
            ids = set()
            for state in self._turns.values():
                if state["status"] == "running" and state.get("loop") is not None:
                    real = state["loop"].session_id
                    if real:
                        ids.add(real)
            return ids

    def interrupt(self, turn_id: str) -> bool:
        """Cooperative stop: the turn ends at its next iteration boundary."""
        with self._lock:
            state = self._turns.get(turn_id)
        loop = state.get("loop") if state else None
        if loop is None:
            raise InvalidParams(f"Неизвестный поворот: {turn_id}")
        loop.request_interrupt()
        return state["status"] == "running"

    def _run(self, turn_id: str, text: str, session_id: str | None, workdir: str | None = None) -> None:
        # reasoning_parts lives on the state so poll sees the growing thoughts.
        # _run signature stays flat; the sink rides through stream below.
        state = self._turns[turn_id]

        def on_delta(delta: str) -> None:
            state["text"] += delta

        try:
            result = self._sessions.stream(
                text, session_id, on_delta, events=state["events"], workdir=workdir,
                approval_sink=state["approval_sink"], reasoning_parts=state["reasoning_parts"],
            )
            state.update(
                status="done",
                session_id=result["session_id"],
                text=result["reply"],  # authoritative final text, not just deltas
                completed=result["completed"],
                exit_reason=result["exit_reason"],
                usage=result["usage"],
                error=result.get("error"),
            )
        except Exception as exc:  # noqa: BLE001 — surfaced to the client via poll
            state.update(status="error", error=str(exc))

    def _prune_locked(self) -> None:
        if len(self._turns) <= self.MAX_TURNS:
            return
        finished = [tid for tid, s in self._turns.items() if s["status"] != "running"]
        while finished and len(self._turns) > self.MAX_TURNS:
            del self._turns[finished.pop(0)]


class RpcDispatcher:
    """Maps JSON-RPC method names to handlers; handlers raise ValueError for bad params."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        from reeve.storage import Storage

        self._storage = Storage(settings.resolve_storage_path())
        self._sessions = SessionRegistry(settings, self._storage)
        self._turns = TurnRunner(self._sessions)

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        handler = getattr(self, f"rpc_{method.replace('.', '_')}", None)
        if handler is None:
            raise MethodNotFound(f"Неизвестный метод: {method}")
        try:
            return handler(**params)
        except TypeError as exc:
            # Missing/extra arguments arrive as TypeError from the signature.
            raise InvalidParams(f"Неверные параметры: {exc}") from exc

    # ------------------------------------------------------------- methods

    def rpc_ping(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "model": self._settings.model,
            "provider": self._settings.config.provider.name,
            "workdir": str(self._settings.resolve_workdir()),
        }

    def rpc_chat_new(self, workdir: str | None = None) -> dict[str, Any]:
        if workdir is not None and not Path(workdir).is_dir():
            raise InvalidParams(f"Папка проекта не найдена: {workdir}")
        return {"session_key": self._sessions.new_session(workdir)}

    def rpc_chat_send(self, text: str, session_id: str | None = None, stream: bool = False,
                      workdir: str | None = None) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise InvalidParams("text обязателен и не может быть пустым")
        if workdir is not None and not Path(workdir).is_dir():
            raise InvalidParams(f"Папка проекта не найдена: {workdir}")
        if stream:
            turn_id = self._turns.start(text, session_id, workdir)
            return {"turn_id": turn_id, "stream": True}
        return self._sessions.send(text, session_id, workdir)

    def rpc_chat_poll(self, turn_id: str) -> dict[str, Any]:
        return self._turns.poll(turn_id)

    def rpc_chat_interrupt(self, turn_id: str) -> dict[str, Any]:
        running = self._turns.interrupt(turn_id)
        return {"interrupted": True, "was_running": running}

    def rpc_sessions_search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        hits = self._storage.search_sessions(query, limit=limit)
        return [asdict(hit) for hit in hits]

    def rpc_sessions_list(self, limit: int = 20, include_archived: bool = False) -> list[dict[str, Any]]:
        sessions = self._storage.recent_sessions(limit=limit, include_archived=include_archived)
        # Пометка «исполняется» — у сессий с работающим ходом (для спиннера
        # в списке задач, как в референсе).
        running = self._turns.running_session_ids()
        for item in sessions:
            item["running"] = item["id"] in running
        return sessions

    def rpc_sessions_archive(self, session_id: str, archived: bool) -> dict[str, Any]:
        try:
            self._storage.set_archived(session_id, archived)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"session_id": session_id, "archived": archived}

    def rpc_sessions_messages(self, session_id: str, limit: int = 30) -> list[dict[str, Any]]:
        """Recent messages of one session (desktop opens a past dialog)."""
        if not self._storage.session_exists(session_id):
            raise InvalidParams(f"Сессия «{session_id}» не найдена")
        messages = self._storage.get_messages(session_id)
        return [
            {
                "role": message.role,
                "content": message.content or "",
                "seq": message.seq,
            }
            for message in messages
            if message.role != "system"
        ][-limit:]

    def rpc_sessions_fork(self, session_id: str, message_seq: int | None = None) -> dict[str, Any]:
        """Branch a session: copy its prefix into a new session and continue there.

        `message_seq` bounds the copied prefix (inclusive); default — the
        whole session. The returned session_id drives the same chat methods.
        """
        try:
            new_id = self._storage.fork_session(session_id, upto_seq=message_seq)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        transcript = self._storage.get_messages(new_id)
        self._sessions.fork(transcript, new_id)
        return {"session_id": new_id}

    def rpc_sessions_rename(self, session_id: str, title: str) -> dict[str, Any]:
        """Set the task title shown in the sidebar and the topbar."""
        try:
            self._storage.rename_session(session_id, title)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"session_id": session_id, "title": title.strip()[:200]}

    def rpc_sessions_pin(self, session_id: str, pinned: bool) -> dict[str, Any]:
        """Pin or unpin the task in the sidebar listing."""
        try:
            self._storage.set_pinned(session_id, pinned)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"session_id": session_id, "pinned": pinned}

    def rpc_sessions_restart(self, session_id: str) -> dict[str, Any]:
        """Re-run the last owner's message from a clean branch of the session.

        A fork up to just before the last user message gets a fresh answer:
        the same task, redone from the same context.
        """
        if not self._storage.session_exists(session_id):
            raise InvalidParams(f"Сессия «{session_id}» не найдена")
        users = [m for m in self._storage.get_messages(session_id) if m.role == "user"]
        if not users:
            raise InvalidParams("В сессии нет сообщений владельца — перезапускать нечего")
        last = users[-1]
        prefix_seq = max((last.seq or 1) - 1, 0)
        new_id = self._storage.fork_session(session_id, upto_seq=prefix_seq)
        transcript = self._storage.get_messages(new_id)
        self._sessions.fork(transcript, new_id)
        result = self._sessions.send(last.content or "", new_id)
        return {"session_id": new_id, "reply": result["reply"]}

    def rpc_models_list(self) -> dict[str, Any]:
        models = list(self._settings.config.models.available)
        current = self._sessions.current_model(None)  # ambient default
        if self._settings.model not in models and current == self._settings.model:
            models.insert(0, self._settings.model)
        return {"models": models, "current": current, "mode": self._sessions.current_mode()}

    def rpc_chat_model(self, model: str, session_id: str | None = None) -> dict[str, Any]:
        try:
            applied = self._sessions.set_model(session_id, model)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"session_id": session_id, "model": applied}

    def rpc_chat_mode(self, mode: str, session_id: str | None = None) -> dict[str, Any]:
        try:
            applied = self._sessions.set_mode(session_id, mode)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"session_id": session_id, "mode": applied}

    def rpc_chat_approve(self, approval_id: str, approved: bool) -> dict[str, Any]:
        try:
            self._sessions.answer_approval(approval_id, approved)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"approval_id": approval_id, "approved": approved}

    def rpc_projects_list(self) -> list[dict[str, Any]]:
        return self._storage.projects()

    def rpc_projects_add(self, name: str, workdir: str) -> dict[str, Any]:
        if not Path(workdir).is_dir():
            raise InvalidParams(f"Папка не найдена: {workdir}")
        try:
            return self._storage.add_project(name, workdir)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc

    def rpc_projects_remove(self, project_id: str) -> dict[str, Any]:
        self._storage.remove_project(project_id)
        return {"removed": project_id}

    def rpc_projects_rename(self, project_id: str, name: str, workdir: str) -> dict[str, Any]:
        if not Path(workdir).is_dir():
            raise InvalidParams(f"Папка не найдена: {workdir}")
        try:
            self._storage.rename_project(project_id, name, workdir)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"project_id": project_id, "name": name.strip()[:200], "workdir": workdir}

    def rpc_projects_pin(self, project_id: str, pinned: bool) -> dict[str, Any]:
        try:
            self._storage.set_project_pinned(project_id, pinned)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc
        return {"project_id": project_id, "pinned": pinned}

    def rpc_usage_summary(self, session_id: str) -> dict[str, Any]:
        if not self._storage.session_exists(session_id):
            raise InvalidParams(f"Сессия «{session_id}» не найдена")
        return self._storage.session_usage(session_id)

    # ---------------------------------------------- desktop side panel

    def _panel_workdir(self, workdir: str | None) -> str:
        """The folder the panel browses: explicit → configured → cwd."""
        resolved = self._settings.resolve_workdir(workdir)
        if not resolved.is_dir():
            raise InvalidParams(f"Папка не найдена: {resolved}")
        return str(resolved)

    def _desk(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a desk backend; its Russian ValueError becomes InvalidParams."""
        try:
            return fn(*args)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc

    def rpc_files_list(self, workdir: str | None = None, path: str = "") -> dict[str, Any]:
        return self._desk(desk.files_list, self._panel_workdir(workdir), path)

    def rpc_files_read(self, workdir: str | None = None, path: str = "") -> dict[str, Any]:
        if not path:
            raise InvalidParams("Не указан путь к файлу")
        return self._desk(desk.files_read, self._panel_workdir(workdir), path)

    def rpc_review_diff(self, workdir: str | None = None) -> dict[str, Any]:
        return self._desk(desk.review_diff, self._panel_workdir(workdir))


class MethodNotFound(Exception):
    pass


class InvalidParams(ValueError):
    pass


def make_handler(settings: Settings):
    """Build a request handler class bound to one dispatcher."""
    dispatcher = RpcDispatcher(settings)

    class RpcHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — stdlib naming
            if self.path != "/rpc":
                self._write_json(404, {"error": "только POST /rpc"})
                return
            if settings.config.server.token:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {settings.config.server.token}":
                    self._write_json(401, {"error": "требуется токен"})
                    return
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            request_id = None
            try:
                payload = json.loads(raw or b"")
                request_id = payload.get("id")
                method = payload["method"]
                params = payload.get("params") or {}
            except (json.JSONDecodeError, KeyError, TypeError):
                self._write_json(200, _error_envelope(request_id, JSON_PARSE_ERROR, "Некорректный JSON-RPC запрос"))
                return
            try:
                result = dispatcher.dispatch(method, params)
                self._write_json(200, {"jsonrpc": "2.0", "id": request_id, "result": result})
            except MethodNotFound as exc:
                self._write_json(200, _error_envelope(request_id, METHOD_NOT_FOUND, str(exc)))
            except (InvalidParams, ValueError) as exc:
                self._write_json(200, _error_envelope(request_id, INVALID_PARAMS, str(exc)))
            except Exception as exc:  # noqa: BLE001 — any failure becomes an RPC error envelope
                self._write_json(200, _error_envelope(request_id, SERVER_ERROR, str(exc)))

        def do_GET(self):  # noqa: N802 — stdlib naming
            """GET /file — raw pdf/image bytes for the desktop preview.

            A webview cannot set an Authorization header, so the (optional)
            token travels in the query string; the request stays local and
            the path is confined to the working folder like every file call.
            """
            parsed = urlsplit(self.path)
            if parsed.path != "/file":
                self._write_json(404, {"error": "только GET /file и POST /rpc"})
                return
            query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
            token = settings.config.server.token
            if token and query.get("token") != token:
                self._write_json(401, {"error": "требуется токен"})
                return
            workdir = query.get("workdir", "") or str(settings.resolve_workdir())
            if not Path(workdir).is_dir():
                self._write_json(400, {"error": "рабочая папка не найдена"})
                return
            try:
                media = desk.files_read(workdir, query.get("path", ""))
            except ValueError as exc:
                self._write_json(400, {"error": str(exc)})
                return
            if media["kind"] not in ("pdf", "image"):
                self._write_json(415, {"error": "по /file отдаются только pdf и картинки"})
                return
            mime = "application/pdf" if media["kind"] == "pdf" else media["mime"]
            body = base64.b64decode(media["content"])
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _write_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:  # keep stdout clean
            pass

    return RpcHandler


def _error_envelope(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class RpcServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, settings: Settings, host: str | None = None, port: int | None = None) -> None:
        server_config = settings.config.server
        # Explicit 0 means "pick an ephemeral port" — `or` would swallow it.
        super().__init__(
            (host if host is not None else server_config.host,
             port if port is not None else server_config.port),
            make_handler(settings),
        )


def serve(settings: Settings, host: str | None = None, port: int | None = None) -> RpcServer:
    """Create (not start) the server — the caller runs serve_forever()."""
    return RpcServer(settings, host, port)
