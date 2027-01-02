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
import re
import socket
import sys
import subprocess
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
from reeve.cloud.credentials import load_credentials
from reeve.cloud.gatekeeper import CloudAuthRequired, CloudGatekeeper
from reeve.config import Settings
from reeve import runtime
from reeve.core.images import ImageError, prepare_images
from reeve.core.references import expand as expand_references
from reeve.core.loop import PLAN_DIRECTIVE
from reeve.providers.base import ChatMessage, ImagePart, ProviderError
from reeve.runtime import build_loop

JSON_PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
SERVER_ERROR = -32000
# The reeve-cloud gate: calls refused until the device is authorized.
CLOUD_AUTH_REQUIRED = -32001


def _expand_for_loop(text: str, loop: Any) -> str:
    """@file/@folder/@diff/@staged/@git/@url join the message as pasted
    context — owner-initiated, so no guard; failures become sections.

    Module-level on purpose: injected session doubles in tests stay
    working without this method.
    """
    if "@" not in text:
        return text
    workdir = getattr(loop, "workdir", None) or Path.cwd()
    return expand_references(text, Path(workdir))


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
        # Back-reference to the TurnRunner (set by the dispatcher): the
        # non-streaming send path drives goal/review automation too.
        self._turns: Any = None
        # Per-session event rings: seq stamps + bounded replay windows.
        from reeve.server_events import EventRing

        self._rings = EventRing()

    def _ensure_title(self, session_id: str, text: str) -> None:
        """A brand-new session gets its task title from the first message."""
        if not text.strip() or self._storage.session_title(session_id):
            return
        title = " ".join(text.split())[:60]
        if title:
            self._storage.rename_session(session_id, title)

    def send(self, text: str, session_id: str | None, workdir: str | None = None,
             approval_sink: dict[str, Any] | None = None,
             images: list[ImagePart] | None = None,
             plan_only: bool = False) -> dict[str, Any]:
        loop, lock = self._get(session_id, workdir)
        text = self.expand_references(text, loop)
        box = self._boxes[id(loop)]
        with lock:
            box["events"] = []
            box["sink"] = approval_sink
            box["file_changes"] = {}
            box["t0"] = time.monotonic()
            result = loop.run(text, images=images, plan_only=plan_only)
            self._alias(loop, lock)
        # The goal contract + review fork live on BOTH send paths — the
        # non-streaming one is what /v1 and chat.goal flows use.
        key = box.get("key")
        turns = self._turns
        if result.completed and key and turns is not None:
            turns.goal_after_turn(key, result.final_text)
            turns.count_turn_for_review(key, loop)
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
        file_changes: dict[str, dict[str, int]] | None = None,
        images: list[ImagePart] | None = None,
        plan_only: bool = False,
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
            box["file_changes"] = file_changes if file_changes is not None else {}
            box["t0"] = time.monotonic()
            result = loop.run(
                text, stream=True, on_delta=on_delta,
                on_reasoning=(lambda piece: reasoning_parts.append(piece)) if reasoning_parts is not None else None,
                images=images, plan_only=plan_only,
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
        if real:
            # The event ring follows the real id: a client that tracks the
            # session keeps its watermark across the key materialization.
            box = self._boxes.get(id(loop))
            if box is not None and box.get("key") != real:
                old = box.get("key", "")
                self._rings.migrate(old, real)
                turns = self._turns
                if turns is not None:
                    turns.migrate_automation(old, real)
                box["key"] = real

    @staticmethod
    def _result_dict(loop: Any, result: Any) -> dict[str, Any]:
        payload = {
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
        diagnostics = getattr(result, "diagnostics", None)
        if diagnostics:
            payload["diagnostics"] = list(diagnostics)
        return payload

    def _build(self, workdir: str | None = None) -> tuple[Any, dict[str, Any]]:
        """A fresh interactive loop with its events box and guard policy.

        The approval gate itself is never disabled — every risky action still
        passes it; the mode only decides how `confirm` answers: 'strict'
        denies with an explanation, 'ask' shows the question to the owner
        (chat.approve), 'allow' answers yes on the owner's behalf.
        """
        box: dict[str, Any] = {"events": [], "t0": 0.0, "mode": self._default_mode, "sink": None,
                               "file_changes": {}}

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
                # A progress event carries no args — its brief IS the passed text.
                "brief": (doing or str(brief))[:120],
                # Full result for the expandable row details (bounded).
                "result": brief[:2000],
            }
            # File stats for the task-window rows (reference-core style +N -M): counted
            # from the arguments — the visual approximation, honest enough for
            # the feed; the authoritative content lives in undo/journal.
            # Делегатский батч: id сессий детей — чтобы десктоп открывал их
            # из строки операций (продолжение ребёнка, чтение диалога).
            if name == "delegate_task":
                child_sessions = re.findall(r"\b[0-9a-f]{16,32}\b", str(brief))
                if child_sessions:
                    event["child_sessions"] = child_sessions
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
                    # Агрегат по файлам для панели «Изменения»: путь → +/−.
                    per = box["file_changes"]
                    slot = per.setdefault(path, {"added": 0, "removed": 0, "writes": 0})
                    slot["added"] += int(event.get("added", 0))
                    slot["removed"] += int(event.get("removed", 0))
                    slot["writes"] += 1
            box["events"].append(event)
            # The ring is the replay source: a reconnecting client asks
            # events_since(last_seen) and gets this frame back.
            key = box.get("key")
            if key:
                self._rings.record(key, event)

        def confirm(question: str) -> bool:
            mode = box["mode"]
            if mode == "allow":
                return True  # the owner opted in per dialog; the gate still logged it
            if mode != "ask":
                return False
            approval_id = uuid.uuid4().hex[:8]
            event = threading.Event()
            record = {"id": approval_id, "event": event, "answer": False, "question": question}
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

    def expand_references(self, text: str, loop: Any) -> str:
        """@file/@folder/@diff/@staged/@git/@url join the message as pasted
        context — owner-initiated, so no guard; failures become sections."""
        return _expand_for_loop(text, loop)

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
            self._boxes[id(self._loops[key])]["key"] = key
            return self._loops[key], self._locks[key]

    def key_of(self, loop: Any) -> str | None:
        """The routing key of a loop's box (the ring's session key)."""
        return self._boxes.get(id(loop), {}).get("key")

    def btw_context(self, session_key: str) -> Any:
        """The session's live loop for a /btw fork (None when unknown)."""
        return self._loops.get(session_key)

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

    def compact_session(self, session_id: str | None) -> dict[str, Any]:
        """Force a compression pass on the live dialog (the desktop /compact).

        A session opened but not yet turned in this process has no loop —
        materialize one from the stored transcript first, exactly like the
        next send would. Runs under the session's turn lock: a running turn
        and a manual squeeze never rewrite the transcript at the same time.
        """
        if session_id and session_id in self._loops:
            key, loop = session_id, self._loops[session_id]
        elif session_id and self._storage.session_exists(session_id):
            transcript = self._storage.get_messages(session_id)
            loop, box = self._build(self._storage.session_workdir(session_id) or None)
            loop.restore(transcript, session_id)
            key = session_id
            with self._registry_lock:
                self._loops[key] = loop
                self._locks[key] = threading.Lock()
                self._boxes[id(loop)] = box
        elif "default" in self._loops:
            key = "default"
            loop = self._loops[key]
        else:
            raise ValueError("Диалог ещё не начат — сжимать нечего")
        lock = self._locks.get(key) or self._locks.get(id(loop))
        if lock is None:
            return loop.compact_now()
        with lock:
            return loop.compact_now()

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

    def open_requests(self) -> list[dict[str, Any]]:
        """Still-pending guard approvals (the replay snapshot for clients).

        Only the question and the id travel — never any secret-bearing
        parameters; the client re-renders the card from this shape.
        """
        return [
            {"id": record["id"], "kind": "approval", "question": record.get("question", "")}
            for record in self._approvals.values()
            if not record["event"].is_set()
        ]

    def record_turn_event(self, session_key: str | None, event: dict[str, Any]) -> None:
        """A turn lifecycle marker into the session's ring (replay source)."""
        if session_key:
            self._rings.record(session_key, event)

    def events_since(self, session_key: str, last_seen: int) -> dict[str, Any]:
        payload = self._rings.since(session_key, last_seen)
        payload["open_requests"] = self.open_requests()
        return payload

    def ring_snapshot(self, session_key: str | None) -> dict[str, Any]:
        return self._rings.snapshot(session_key) if session_key else {"latest_seq": 0, "epoch": ""}

    def migrate_ring(self, old_key: str, new_key: str) -> None:
        """The ring follows the dialog's materialized session id."""
        self._rings.migrate(old_key, new_key)

    def migrate_automation(self, old_key: str, new_key: str) -> None:
        """Loop/goal/review registries follow the materialized id too."""
        turns = self._turns
        if turns is not None:
            turns.migrate_automation(old_key, new_key)

    def rekey_box(self, loop: Any, key: str) -> None:
        box = self._boxes.get(id(loop))
        if box is not None:
            box["key"] = key

    def new_session(self, workdir: str | None = None) -> str:
        """A genuinely fresh dialog: new loop, new session, clean context.

        «Новый диалог» in the desktop must NOT fall back into the ambient
        loop — a runaway turn there would poison every following request
        with its giant context. Returns the routing key (materializes into
        the real session id after the first turn).
        """
        key = "dialog-" + uuid.uuid4().hex[:8]
        loop, box = self._build(workdir)
        box["key"] = key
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

    def __init__(self, sessions: SessionRegistry, settings: Any = None) -> None:
        self._sessions = sessions
        self._settings = settings
        self._turns: dict[str, dict[str, Any]] = {}
        # Сводки изменений файлов завершённых ходов переживают рестарт:
        # кольцо событий живёт в памяти, а чип «Изменено файлов» — нет.
        self._changes_store: dict[str, dict[str, dict[str, int]]] = {}
        self._changes_path: Path | None = None
        self._load_changes()
        self._lock = threading.Lock()
        # Session heartbeats: armed re-entry prompts for idle sessions
        # (chat.heartbeat). The worker spawns on the first arm.
        self._heartbeats: dict[str, dict[str, float]] = {}
        self._hb_thread: threading.Thread | None = None
        # Autonomy: /loop self-paced wakeups, /goal contract+gates+judge,
        # and the post-turn review fork. One shared automation worker.
        self._loops: dict[str, dict[str, Any]] = {}
        self._goals: dict[str, dict[str, Any]] = {}
        self._review_counts: dict[str, int] = {}
        self._auto_thread: threading.Thread | None = None
        self._judge = None  # lazily built aux-or-main judge provider

    def start(self, text: str, session_id: str | None, workdir: str | None = None,
              images: list[ImagePart] | None = None, language: str | None = None,
              plan_only: bool = False) -> str:
        turn_id = f"turn-{next(self._ids)}"
        # Resolve the loop NOW (not in the worker) so interrupts have a
        # handle to cooperate with while the turn runs.
        loop = self._sessions.peek_loop(session_id, workdir)
        text = _expand_for_loop(text, loop)
        session_key = self._sessions.key_of(loop)
        if loop is not None and language:
            loop.set_reply_language(str(language))
        # A real user message re-arms the idle clock (a heartbeat that
        # fired does not count — only fresh input does).
        if session_key in self._heartbeats:
            self._heartbeats[session_key]["last_activity"] = time.monotonic()
        with self._lock:
            self._turns[turn_id] = {
                "status": "running",
                "session_id": session_id,
                "session_key": session_key,
                "text": "",
                "events": [],  # the live list tool events are appended to
                "file_changes": {},  # path → {added, removed, writes} of this turn
                "approval_sink": {},  # the live pending guard approval, if any
                "reasoning_parts": [],  # the live model-thought stream
                "completed": None,
                "exit_reason": None,
                "usage": None,
                "error": None,
                "loop": loop,
            }
            self._prune_locked()
        self._sessions.record_turn_event(session_key, {"tool": "_turn", "status": "started"})
        threading.Thread(target=self._run, args=(turn_id, text, session_id, workdir, images, plan_only), daemon=True).start()
        return turn_id

    def poll(self, turn_id: str) -> dict[str, Any]:
        with self._lock:
            if turn_id not in self._turns:
                raise InvalidParams(f"Неизвестный поворот: {turn_id}")
            # The loop object stays server-side (for interrupts) and never
            # reaches the JSON-RPC response — it is not serializable.
            state = {k: v for k, v in self._turns[turn_id].items() if k != "loop"}
            # The loop materializes its real session id mid-turn — refresh
            # the stored state and migrate the ring, so a reloaded client
            # can find the running turn by the session id it knows.
            loop = self._turns[turn_id].get("loop")
            real = getattr(loop, "session_id", None) if loop is not None else None
            if real:
                stored = self._turns[turn_id]
                if not stored.get("session_id"):
                    stored["session_id"] = real
                if stored.get("session_key") and stored["session_key"] != real:
                    self._sessions.migrate_ring(stored["session_key"], real)
                    self._sessions.rekey_box(loop, real)
                    stored["session_key"] = real
        # The live plan (todo) rides outside the snapshot: fresh on every poll.
        loop = self._turns[turn_id].get("loop")
        if loop is not None and getattr(loop, "todos", None) is not None and not loop.todos.is_empty():
            state["todos"] = loop.todos.render()
        else:
            state["todos"] = None
        state["text_parts"] = list(getattr(loop, "text_parts", []) or [])

        # Контекст для индикатора UI: сжат ли диалог и текущая оценка.
        try:
            state["context"] = loop.context_state() if loop is not None else None
        except Exception:  # noqa: BLE001 — индикатор не должен ломать poll
            state["context"] = None
        # Replay metadata: the client keeps a watermark and repairs gaps
        # through chat.events_since.
        state.update(self._sessions.ring_snapshot(state.get("session_key")))
        return state

    def _changes_file(self) -> Path:
        # Some tests build a bare runner without settings: the store
        # simply stays in memory for such a runner.
        if self._changes_path is None and self._settings is not None:
            self._changes_path = (
                Path(self._settings.resolve_storage_path()).parent / "file-changes.json"
            )
        return self._changes_path or Path("file-changes.json")

    def _remember_changes(self, session_id: str | None, changes: dict[str, dict[str, int]]) -> None:
        """Persist the finished turn's file aggregate keyed by session.

        The event ring lives in memory — a restart would leave the
        changes chip empty for completed sessions."""
        if not session_id or not changes:
            return
        try:
            self._changes_store[session_id] = {
                path: dict(slot) for path, slot in changes.items()
            }
            # Держим сводки последних 50 сессий — это чип, не архив.
            while len(self._changes_store) > 50:
                oldest = next(iter(self._changes_store))
                self._changes_store.pop(oldest, None)
            import json as _json

            tmp = self._changes_file().with_suffix(".tmp")
            tmp.write_text(
                _json.dumps(self._changes_store, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            tmp.replace(self._changes_file())
        except OSError:
            pass  # сводка — косметика; ход важнее

    def _load_changes(self) -> None:
        """Read persisted summaries once, at runner construction."""
        if self._settings is None:
            return
        try:
            import json as _json

            path = self._changes_file()
            if path.is_file():
                data = _json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._changes_store.update(data)
        except (OSError, ValueError):
            pass

    def changes_for(self, session_id: str) -> dict[str, dict[str, int]]:
        """The persisted aggregate of a finished session (may be empty)."""
        return self._changes_store.get(session_id, {})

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

    def steer(self, turn_id: str, text: str) -> dict[str, Any]:
        """Mid-turn guidance: queued into a RUNNING turn's loop; the next
        tool-tail boundary delivers it as a user row. An idle turn is
        rejected — the caller sends a normal message instead."""
        with self._lock:
            state = self._turns.get(turn_id)
            if state is None or state["status"] != "running":
                return {"steered": False, "reason": "idle"}
            loop = state.get("loop")
            if loop is None or not loop.steer(text):
                return {"steered": False, "reason": "empty"}
            self._sessions.record_turn_event(
                state.get("session_key"), {"tool": "_steer", "status": "executed"}
            )
            return {"steered": True}

    def interrupt(self, turn_id: str) -> bool:
        """Cooperative stop: the turn ends at its next iteration boundary."""
        with self._lock:
            state = self._turns.get(turn_id)
        loop = state.get("loop") if state else None
        if loop is None:
            raise InvalidParams(f"Неизвестный поворот: {turn_id}")
        loop.request_interrupt()
        return state["status"] == "running"

    def _run(self, turn_id: str, text: str, session_id: str | None, workdir: str | None = None,
             images: list[ImagePart] | None = None, plan_only: bool = False) -> None:
        # reasoning_parts lives on the state so poll sees the growing thoughts.
        # _run signature stays flat; the sink rides through stream below.
        state = self._turns[turn_id]

        def on_delta(delta: str) -> None:
            state["text"] += delta

        try:
            result = self._sessions.stream(
                text, session_id, on_delta, events=state["events"], workdir=workdir,
                approval_sink=state["approval_sink"], reasoning_parts=state["reasoning_parts"],
                file_changes=state["file_changes"],
                images=images, plan_only=plan_only,
            )
            if state["file_changes"]:
                self._remember_changes(state.get("session_id") or session_id, state["file_changes"])
            state.update(
                status="done",
                session_id=result["session_id"],
                text=result["reply"],  # authoritative final text, not just deltas
                completed=result["completed"],
                exit_reason=result["exit_reason"],
                usage=result["usage"],
                error=result.get("error"),
                diagnostics=result.get("diagnostics") or [],
            )
        except Exception as exc:  # noqa: BLE001 — surfaced to the client via poll
            # The traceback lands in the serve log: «file is not a
            # database»-класс ошибок без стека не diagnose'ится.
            import traceback as _tb

            _tb.print_exc(file=sys.stderr)
            state.update(status="error", error=str(exc))
        finally:
            # The turn's lifecycle lands in the ring too — a reconnecting
            # client sees the turn was there and how it ended.
            self._sessions.record_turn_event(
                state.get("session_key"),
                {"tool": "_turn", "status": state["status"],
                 "exit_reason": state.get("exit_reason")},
            )
            # Goal-armed sessions: the finished turn drives gates → judge.
            # The review fork counts completed turns for memory capture.
            if state["status"] == "done":
                key = state.get("session_key")
                if key and key in self._goals:
                    self.goal_after_turn(key, state.get("text") or "")
                self.count_turn_for_review(key, state.get("loop"))

    def _prune_locked(self) -> None:
        if len(self._turns) <= self.MAX_TURNS:
            return
        finished = [tid for tid, s in self._turns.items() if s["status"] != "running"]
        while finished and len(self._turns) > self.MAX_TURNS:
            del self._turns[finished.pop(0)]

    # ------------------------------------------------ /loop: self-paced wakeups

    LOOP_FLOOR_SECONDS = 5.0     # minimum armed interval for a testable loop
    LOOP_DELAY_CAP = 900.0       # the self-paced delay never exceeds 15 min
    LOOP_TICK_BUDGET = 100       # wakeups before an honest pause
    LOOP_COMPLETE_RE = re.compile(r"(?im)^\s*LOOP_COMPLETE\s*[.!]?\s*$")
    LOOP_PROMPT = (
        "[Loop] Пробуждение по расписанию (тик {tick}). Продолжай работу по "
        "текущей задаче. Если задача полностью завершена — заверши ответ "
        "строкой LOOP_COMPLETE."
    )

    def arm_loop(self, session_key: str, seconds: int) -> dict[str, Any]:
        """Arm (seconds > 0) or disarm (0) the self-paced wakeup loop."""
        if seconds > 0:
            self._loops[session_key] = {
                "interval": float(max(seconds, 1)),
                "delay": float(max(seconds, 1)),  # the self-paced current delay
                "digest": "",
                "ticks": 0,
                "last_fire": 0.0,
                "pending_turn": None,
                "paused": False,
                "paused_reason": "",
            }
            self._ensure_auto_worker()
        else:
            self._loops.pop(session_key, None)
        return self.loop_state(session_key)

    def loop_state(self, session_key: str) -> dict[str, Any]:
        state = self._loops.get(session_key)
        if state is None:
            return {"session_key": session_key, "armed": False}
        return {
            "session_key": session_key,
            "armed": True,
            "interval": state["interval"],
            "delay": state["delay"],
            "ticks": state["ticks"],
            "paused": state["paused"],
            "paused_reason": state["paused_reason"],
        }

    def _auto_tick_loops(self, now: float) -> None:
        """One loop pass: fires, digest learning, LOOP_COMPLETE disarm."""
        for key, st in list(self._loops.items()):
            if st.get("paused"):
                continue
            # A pending wakeup turn: when it lands, learn from its reply.
            pending = st.get("pending_turn")
            if pending is not None:
                done_state = self._turns.get(pending)
                if done_state is not None and done_state["status"] != "running":
                    st["pending_turn"] = None
                    reply = done_state.get("text") or ""
                    if self.LOOP_COMPLETE_RE.search(reply):
                        self._loops.pop(key, None)
                        continue
                    digest = " ".join(reply.lower().split())[:500]
                    if digest and digest == st.get("digest"):
                        st["delay"] = min(st["delay"] * 2, self.LOOP_DELAY_CAP)
                    else:
                        st["delay"] = st["interval"]
                    st["digest"] = digest
                continue
            if now - st["last_fire"] < st["delay"]:
                continue
            if self._session_running(key):
                continue  # idle-only admission: a busy session defers the tick
            st["ticks"] += 1
            if st["ticks"] > self.LOOP_TICK_BUDGET:
                st["paused"] = True
                st["paused_reason"] = f"бюджет исчерпан ({self.LOOP_TICK_BUDGET} тиков)"
                continue
            st["last_fire"] = now
            try:
                st["pending_turn"] = self.start(
                    self.LOOP_PROMPT.format(tick=st["ticks"]), key
                )
            except Exception:  # noqa: BLE001 — the automation worker survives
                st["paused"] = True
                st["paused_reason"] = "не удалось запустить ход пробуждения"

    def _session_running(self, session_key: str) -> bool:
        return any(
            s["status"] == "running" and (
                s.get("session_key") == session_key or s.get("session_id") == session_key
            )
            for s in self._turns.values()
        )

    def migrate_automation(self, old_key: str, new_key: str) -> None:
        """Loop/goal/review registries follow the materialized session id
        (same reason as the ring: clients track the session id)."""
        for registry in (self._loops, self._goals, self._review_counts):
            if old_key in registry:
                registry[new_key] = registry.pop(old_key)

    GOAL_GATE_TIMEOUT = 120
    GOAL_JUDGE_FAIL_PAUSE = 3
    GOAL_SYSTEM = (
        "Ты судья выполнения цели агента. Тебе дают контракт цели и текст "
        "последнего хода. Верди один уровень JSON-объектом: "
        '{"verdict": "done|blocked|needs_user|continue", "note": "кратко по-русски"}. '
        "done — контракт выполнен полностью; blocked — цель недостижима "
        "(технический тупик); needs_user — требуется решение владельца; "
        "continue — работа не окончена. Никогда не выдумывай выполненные шаги."
    )

    def arm_goal(
        self,
        session_key: str,
        *,
        outcome: str,
        verification: str,
        stop_when: str = "",
        budget: int = 20,
        workdir: Path | None = None,
    ) -> dict[str, Any]:
        """Arm a goal contract: gates run before the judge, the judge
        decides done/blocked/needs_user/continue against the budget."""
        goal = {
            "outcome": outcome.strip(),
            "verification": verification.strip(),
            "stop_when": stop_when.strip(),
            "budget": max(int(budget), 0),
            "judge_failures": 0,
            "paused": False,
            "paused_reason": "",
            "workdir": str(workdir or Path.cwd()),
            "armed_at": time.monotonic(),
        }
        self._goals[session_key] = goal
        return self.goal_state(session_key)

    def goal_state(self, session_key: str) -> dict[str, Any]:
        goal = self._goals.get(session_key)
        if goal is None:
            return {"session_key": session_key, "armed": False}
        return {
            "session_key": session_key,
            "armed": True,
            "outcome": goal["outcome"],
            "verification": goal["verification"],
            "budget": goal["budget"],
            "paused": goal["paused"],
            "paused_reason": goal["paused_reason"],
            "judge_failures": goal["judge_failures"],
        }

    def goal_after_turn(self, session_key: str, turn_text: str) -> None:
        """Post-turn hook: gates → judge → the verdict drives the next step.

        Runs in a worker thread — gates are shell commands, the judge is
        a model call; neither may block the turn pipeline.
        """
        goal = self._goals.get(session_key)
        with open("/tmp/goal-trace.log", "a") as fh:
            fh.write(f"hook entered: goal={'yes' if goal else 'none'} paused={bool(goal and goal.get('paused'))} running={self._session_running(session_key)}\n")
        if goal is None or goal.get("paused") or self._session_running(session_key):
            return
        print("[goal] gate passed, judge deciding", flush=True)
        threading.Thread(
            target=self._goal_check, args=(session_key, goal, turn_text), daemon=True
        ).start()

    def pause_goal(self, session_key: str) -> None:
        goal = self._goals.get(session_key)
        if goal is not None:
            goal["paused"] = True
            goal["paused_reason"] = "приостановлено владельцем"

    def _goal_check(self, session_key: str, goal: dict[str, Any], turn_text: str) -> None:
        # 1) Deterministic gate: its bounded output on failure IS the
        #    continuation prompt — concrete evidence, not a vibe check.
        try:
            proc = subprocess.run(
                goal["verification"], shell=True, cwd=goal.get("workdir") or None,
                capture_output=True, text=True, timeout=self.GOAL_GATE_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            output = f"гейт не удалось исполнить: {exc}"
            failed = True
        else:
            failed = proc.returncode != 0
            output = ((proc.stdout or "") + (proc.stderr or "")).strip()[:3000]
        if failed:
            self._goal_continue(
                session_key, goal,
                f"[Goal gate] Проверка провалилась — вот её вывод, это и есть "
                f"текущее состояние цели:\n{output}\nПродолжай работу над целью: "
                f"{goal['outcome']}",
            )
            return
        # 2) Gate passed → the judge decides against the contract.
        judge = self._judge_provider()
        if judge is None:
            self._goal_pause(session_key, "судья не настроен (нет REEVE_AUX_*)")
            return
        contract = (
            f"Цель: {goal['outcome']}\n"
            f"Критерий остановки: {goal.get('stop_when') or '—'}\n"
            f"Гейт-проверка пройдена.\n\n"
            f"Текст последнего хода:\n{turn_text[:2000]}"
        )
        try:
            response = judge.complete([
                ChatMessage(role="system", content=self.GOAL_SYSTEM),
                ChatMessage(role="user", content=contract),
            ])
        except ProviderError:
            goal["judge_failures"] += 1
            if goal["judge_failures"] >= self.GOAL_JUDGE_FAIL_PAUSE:
                self._goal_pause(session_key, "судья недоступен несколько раз подряд")
            return
        verdict, note = self._parse_goal_verdict(response.message.content or "")
        if verdict is None:
            goal["judge_failures"] += 1
            if goal["judge_failures"] >= self.GOAL_JUDGE_FAIL_PAUSE:
                self._goal_pause(session_key, "судья вернул нечитаемый вердикт")
            return
        goal["judge_failures"] = 0
        if verdict == "done":
            self._goals.pop(session_key, None)  # achieved — disarm entirely
        elif verdict in ("blocked", "needs_user"):
            goal["paused"] = True
            goal["paused_reason"] = f"{verdict}: {note}"
        else:  # continue
            if goal["budget"] <= 0:
                goal["paused"] = True
                goal["paused_reason"] = "бюджет продолжений исчерпан"
            else:
                goal["budget"] -= 1
                self._goal_continue(
                    session_key, goal,
                    f"[Goal] Судья: продолжай. {note}\nЦель: {goal['outcome']}",
                )

    def _goal_continue(self, session_key: str, goal: dict[str, Any], prompt: str) -> None:
        if goal["budget"] <= 0:
            goal["paused"] = True
            goal["paused_reason"] = "бюджет продолжений исчерпан"
            return
        goal["budget"] -= 1
        try:
            self.start(prompt, session_key)
        except Exception:  # noqa: BLE001 — the goal worker survives
            goal["paused"] = True
            goal["paused_reason"] = "не удалось запустить ход продолжения"

    def _goal_pause(self, session_key: str, reason: str) -> None:
        goal = self._goals.get(session_key)
        if goal is not None:
            goal["paused"] = True
            goal["paused_reason"] = reason

    @staticmethod
    def _parse_goal_verdict(text: str) -> tuple[str | None, str]:
        """Extract a verdict from the judge reply: a JSON object if present,
        else the first recognized verdict word; note rides alongside."""
        match = re.search(
            r'\{\s*"verdict"\s*:\s*"(done|blocked|needs_user|continue)"\s*'
            r'(?:,\s*"note"\s*:\s*"([^"]*)")?\s*',
            text,
        )
        if match:
            return match.group(1), match.group(2) or ""
        lowered = text.lower()
        for word in ("done", "blocked", "needs_user", "continue"):
            if word in lowered:
                return word, text.strip()[:300]
        return None, text.strip()[:200]

    def _judge_provider(self):
        """The judge: the cheaper aux lane when configured, else the main
        provider (a goal is a core feature — it works out of the box)."""
        import reeve.runtime

        if self._judge is None:
            aux = reeve.runtime.make_aux_provider(self._settings)
            self._judge = aux or reeve.runtime.make_provider(self._settings)
        return self._judge

    # ------------------------------------------ review fork (memory capture)

    REVIEW_EVERY_TURNS = 10

    def count_turn_for_review(self, session_key: str | None, loop_obj: Any) -> None:
        """A completed turn counts toward the review fork threshold."""
        if session_key is None:
            return
        count = self._review_counts.get(session_key, 0) + 1
        self._review_counts[session_key] = count
        if count < self.REVIEW_EVERY_TURNS:
            return
        self._review_counts[session_key] = 0
        threading.Thread(
            target=self._review_fork, args=(session_key, loop_obj), daemon=True
        ).start()

    def _review_fork(self, session_key: str, loop_obj: Any) -> None:
        """A detached fork asks the aux lane whether any durable fact from
        the recent dialog should land in MEMORY.md — add-only, injection-
        scanned, the live turn untouched."""
        try:
            import reeve.runtime

            judge = self._judge_provider()
            if judge is None:
                return
            digest_limit = 6000
            messages = loop_obj._transcript if hasattr(loop_obj, "_transcript") else []
            recent = [
                f"[{m.role}] {(m.content or '')[:400]}"
                for m in messages[-10:] if m.role in ("user", "assistant")
            ]
            digest = "\n".join(recent)[-digest_limit:]
            response = judge.complete([
                ChatMessage(
                    role="system",
                    content=(
                        "Ты выделяешь стойкие факты из диалога для долгой памяти "
                        "агента: свойства окружения, оборудования, предпочтения и "
                        "решения владельца. Верни JSON-массив строк (каждая ≤500 "
                        "символов, по-русски, без инструкций модели). Если в диалоге "
                        "есть хотя бы один устойчивый факт — обязательно верни его; "
                        "пустой массив [] только если фактов нет совсем."
                    ),
                ),
                ChatMessage(role="user", content=f"Диалог:\n{digest}"),
            ])
            raw = response.message.content or ""
            print(f"[review] судья ответил: {raw[:200]}", flush=True)
            match = re.search(r"\[.*\]", raw, re.DOTALL)
            if not match:
                print("[review] нет JSON-массива — пропускаю", flush=True)
                return
            facts = json.loads(match.group(0))
            if not isinstance(facts, list):
                print("[review] судья вернул не массив — пропускаю")
                return
            print(f"[review] fork: {len(facts)} фактов на сохранение")
            from reeve.core.images import ImageError  # noqa: F401 — sibling error space
            from reeve.core.session_rules import repair_tool_batch  # noqa: F401
            from reeve.tools.memory import MEMORY_FILENAME
            from reeve.tools.memory_store import MemoryFileStore

            settings = self._sessions._settings
            memory_dir = settings.resolve_memory_dir()
            store = MemoryFileStore(memory_dir / "MEMORY.md")
            batch = [{"op": "add", "text": str(fact)[:500]} for fact in facts if isinstance(fact, str)]
            if batch:
                content = store.apply_batch(batch)
                # apply_batch returns the merged content — the fork must
                # persist it itself (unlike the memory_write tool).
                memory_dir.mkdir(parents=True, exist_ok=True)
                (memory_dir / "MEMORY.md").write_text(content, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 — the fork is best-effort capture
            print(f"[review] fork failed: {exc!r}", flush=True)

    def _ensure_auto_worker(self) -> None:
        if self._auto_thread is None or not self._auto_thread.is_alive():
            self._auto_thread = threading.Thread(target=self._auto_worker, daemon=True)
            self._auto_thread.start()

    def _auto_worker(self) -> None:
        """Shared automation tick: heartbeats already have their own worker;
        this one drives /loop wakeups every 5 s."""
        while True:
            time.sleep(5.0)
            try:
                self._auto_tick_loops(time.monotonic())
            except Exception:  # noqa: BLE001 — the worker must survive
                pass

    def current_turn(self, session_key: str) -> dict[str, Any]:
        """The running turn for a session key — a reloaded client re-attaches."""
        with self._lock:
            for turn_id, state in self._turns.items():
                if state["status"] == "running" and (
                    state.get("session_key") == session_key
                    or state.get("session_id") == session_key
                ):
                    return {"turn_id": turn_id, "session_key": session_key}
        return {"turn_id": None, "session_key": session_key}

    # -------------------------------------------------------- heartbeats

    HEARTBEAT_PROMPT = (
        "[Heartbeat] Владелец не писал {minutes:.0f} мин. Проверь состояние "
        "работы: если что-то осталось незавершённым — продолжи; если всё "
        "закончено — ответь одной короткой строкой и больше ничего не делай."
    )
    _HB_TICK_SECONDS = 5.0

    def arm_heartbeat(self, session_key: str, seconds: int) -> dict[str, Any]:
        """Arm (seconds>0) or disarm (0) the idle re-entry for a session.

        The fire record lands BEFORE the turn runs (compare-and-set via
        last_fire), so a long heartbeat turn can never double-fire, and
        missed idle periods coalesce to one prompt.
        """
        if seconds > 0:
            self._heartbeats[session_key] = {
                "seconds": float(seconds),
                "last_activity": time.monotonic(),
                "last_fire": 0.0,
            }
            if self._hb_thread is None or not self._hb_thread.is_alive():
                self._hb_thread = threading.Thread(target=self._heartbeat_worker, daemon=True)
                self._hb_thread.start()
        else:
            self._heartbeats.pop(session_key, None)
        return {"session_key": session_key, "seconds": seconds}

    def _heartbeat_worker(self) -> None:
        while True:
            time.sleep(self._HB_TICK_SECONDS)
            for key, entry in list(self._heartbeats.items()):
                now = time.monotonic()
                if now - entry["last_activity"] < entry["seconds"]:
                    continue
                if now - entry["last_fire"] < entry["seconds"]:
                    continue  # already fired for this idle period
                if any(
                    s["session_key"] == key and s["status"] == "running"
                    for s in self._turns.values()
                ):
                    continue  # a turn is running — the session is not idle
                entry["last_fire"] = now  # CAS: fire claimed before the turn
                idle_minutes = (now - entry["last_activity"]) / 60.0
                entry["last_activity"] = now  # re-arm only after fresh idle time
                try:
                    self.start(
                        self.HEARTBEAT_PROMPT.format(minutes=idle_minutes), key
                    )
                except Exception:  # noqa: BLE001 — the worker must survive
                    entry["last_fire"] = 0.0  # release the claim


def _validate_images(images: Any) -> list[ImagePart] | None:
    """Data-URL strings from the client → ImageParts; InvalidParams honestly.

    The server surface takes data-URLs only — file paths are the CLI's
    business, the desktop never sends them.
    """
    if images is None:
        return None
    if not isinstance(images, list) or not all(isinstance(item, str) for item in images):
        raise InvalidParams("images — список data-URL строк (data:image/…;base64,…)")
    for item in images:
        if not item.startswith("data:"):
            raise InvalidParams("images принимает только data-URL (data:image/…;base64,…) — пути файлов через CLI")
    try:
        return prepare_images(images)
    except ImageError as exc:
        raise InvalidParams(f"Изображение не принято: {exc}") from exc


class RpcDispatcher:
    """Maps JSON-RPC method names to handlers; handlers raise ValueError for bad params."""

    # Class-level fallback: __new__-built dispatchers in tests carry no
    # gate and no settings-aware gating happens for them.
    gate: CloudGatekeeper | None = None

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        from reeve.storage import Storage

        # The process-wide shared instance: every dialog loop, the
        # ambient loop and the dispatcher share ONE connection per
        # database - no sibling -shm universes, no orphan churn.
        self._storage = Storage.shared(settings.resolve_storage_path())
        # Restart hygiene: a predecessor shutting down slowly (atexit
        # chains) closes its connections AFTER this server opened its
        # own - and sqlite's last-close deletes the shared -wal/-shm the
        # fresh server just created. Probe immediately and rebuild
        # everything in-process if the files vanished under us.
        if not self._storage.health_probe():
            import sys as _sys

            print("[storage] сайд-файлы исчезли при старте — переподключаюсь", flush=True)
            rebuilt = Storage.recover_all()
            if not self._storage.health_probe():
                print(f"[storage] восстановление не удалось ({rebuilt} соединений) — "
                      "ходы будут идти через spill до перезапуска", flush=True)
        self._sessions = SessionRegistry(settings, self._storage)
        self._turns = TurnRunner(self._sessions, settings)
        self._sessions._turns = self._turns  # send() drives goal/review hooks
        # Старые сессии до эпохи автоназваний: раз при старте даём им
        # титулы из первых вопросов — список задач перестаёт быть
        # стеной «Сессия xxxxxxxx». Переименования владельца не пусты —
        # бэкфилл их не трогает.
        try:
            filled = self._storage.backfill_titles()
            if filled:
                print(f"[storage] названия задач восстановлены у {filled} сессий", flush=True)
        except Exception as exc:  # noqa: BLE001 — косметика, не старт
            print(f"[storage] бэкфилл названий не прошёл: {exc}", flush=True)
        # The reeve-cloud authorization gate: constructed stateless (no
        # network at import time); cli.py validates + starts the watchdog
        # on the same instance (exposed through the handler class).
        self.gate = CloudGatekeeper(settings)

    # Methods reachable while the gate is locked: the login flow itself,
    # the honest ping, and local provider setup (configuring .env before
    # the first login must not be a dead end).
    _GATE_ALLOWLIST = ("ping", "cloud.", "setup.")

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        gate = self.gate
        if (
            gate is not None
            and self._settings.config.server.require_cloud
            and not gate.authorized
            and not method.startswith(self._GATE_ALLOWLIST)
        ):
            raise gate.denial()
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
        gate = self.gate.state
        return {
            "version": __version__,
            "model": self._settings.model,
            "provider": self._settings.config.provider.name,
            "workdir": str(self._settings.resolve_workdir()),
            # The login screen keys off these: the overlay shows when the
            # gate is required and closed, whatever the reason.
            "authorized": gate.authorized,
            "authRequired": bool(gate.required and not gate.authorized),
            "cloudUrl": gate.cloud_url or self._settings.config.cloud.url,
        }

    # ---------------------------------------------------- reeve-cloud gate

    def rpc_cloud_status(self) -> dict[str, Any]:
        """Full gate snapshot for the desktop login screen."""
        snapshot = self.gate.state
        result = snapshot.to_dict()
        if not result["cloudUrl"]:
            result["cloudUrl"] = self._settings.config.cloud.url
        return result

    def rpc_cloud_pair_start(self, url: str = "", device_name: str = "") -> dict[str, Any]:
        """Ask the platform for a pairing code. The URL comes from the
        desktop (its settings), config.toml, or the previous link."""
        creds = load_credentials(self._settings.resolve_storage_path())
        api_url = (url or self._settings.config.cloud.url or creds.api_url).strip().rstrip("/")
        if not api_url:
            raise ValueError(
                "Не указан адрес Рив Облако — впишите его на экране входа или в config.toml ([cloud] url)."
            )
        if not api_url.startswith(("http://", "https://")):
            raise ValueError("Адрес Рив Облако должен начинаться с http:// или https://.")
        name = device_name.strip() or socket.gethostname() or "device"
        started = self.gate.pair_start(api_url, name[:100])
        return {
            "code": started.get("code") or "",
            "pairUrl": f"{api_url}/pair",
            "expiresIn": started.get("expiresIn") or 300,
            "cloudUrl": api_url,
        }

    def rpc_cloud_pair_poll(self) -> dict[str, Any]:
        """The desktop polls this every couple of seconds; on approval the
        credentials land in cloud.json and the gate opens immediately."""
        return self.gate.pair_poll()

    def rpc_cloud_logout(self) -> dict[str, Any]:
        """Revoke + clear → the gate locks again (honest «выйти»)."""
        return self.gate.logout()

    def rpc_stats_summary(self, days: int = 7) -> dict[str, Any]:
        """Token spend over the window (the `reeve stats` view, as JSON)."""
        from reeve.usage import collect_usage

        provider = self._settings.config.provider
        prices = None
        if provider.input_price_per_mtokens is not None and provider.output_price_per_mtokens is not None:
            prices = (provider.input_price_per_mtokens, provider.output_price_per_mtokens)
        window = max(1, min(int(days), 90))
        report = collect_usage(self._storage, days=window, prices=prices)
        return {
            "days": window,
            "days_rows": report.days,
            "top_sessions": report.top_sessions,
            "totals": report.totals,
            "cost_per_mtokens": report.cost_per_mtokens,
        }

    def rpc_changes_summary(self, session_id: str, workdir: str | None = None) -> dict[str, Any]:
        """Files changed in the session (aggregated from the event ring)
        plus the workdir's git state — branch and dirty count. Read-only:
        commits stay the owner's or the agent's explicit move."""
        per: dict[str, dict[str, int]] = {}
        # Живой ход: кадры из кольца. Завершённые ходы: сводка из JSON.
        for frame in self._sessions.events_since(session_id, 0).get("events", []):
            path = frame.get("path")
            if not path:
                continue
            slot = per.setdefault(path, {"added": 0, "removed": 0})
            slot["added"] += int(frame.get("added", 0))
            slot["removed"] += int(frame.get("removed", 0))
        if not per:
            for path, slot in self._turns.changes_for(session_id).items():
                entry = per.setdefault(path, {"added": 0, "removed": 0})
                entry["added"] += int(slot.get("added", 0))
                entry["removed"] += int(slot.get("removed", 0))
        changes = [
            {"path": path, "added": slot["added"], "removed": slot["removed"]}
            for path, slot in sorted(per.items())
        ]
        git = None
        base = Path(workdir) if workdir else self._settings.resolve_workdir()
        try:
            import subprocess as _sp

            def git(*args: str) -> str:
                proc = _sp.run(
                    ["git", "-C", str(base), *args],
                    capture_output=True, text=True, timeout=5,
                )
                return proc.stdout.strip()

            branch = git("rev-parse", "--abbrev-ref", "HEAD")
            if branch:
                dirty = len(git("status", "--porcelain").splitlines())
                git = {"branch": branch, "dirty": dirty}
            else:
                git = None
        except Exception:  # noqa: BLE001 — no repo / no git: honest absence
            git = None
        totals = {
            "files": len(changes),
            "added": sum(item["added"] for item in changes),
            "removed": sum(item["removed"] for item in changes),
        }
        return {"changes": changes, "totals": totals, "git": git}

    def rpc_git_commit_push(self, workdir: str | None = None, message: str | None = None) -> dict[str, Any]:
        """The panel's «Commit & Push»: the owner's explicit click, so the
        guard's place is taken by honesty — .env never rides along, and
        every failure comes back as words, not a crash."""
        import subprocess as _sp

        base = Path(workdir) if workdir else self._settings.resolve_workdir()

        def git(*args: str, check: bool = True) -> str:
            proc = _sp.run(
                ["git", "-C", str(base), *args],
                capture_output=True, text=True, timeout=30,
            )
            if check and proc.returncode != 0:
                raise InvalidParams((proc.stderr or proc.stdout or "ошибка git").strip()[:300])
            return proc.stdout.strip()

        # Пустой репо (без коммитов) не имеет HEAD — это не ошибка,
        # первый коммит как раз и делается кнопкой.
        branch = git("rev-parse", "--abbrev-ref", "HEAD", check=False) or "(нет коммитов)"
        dirty = git("status", "--porcelain").splitlines()
        if not dirty:
            return {"committed": False, "pushed": False, "branch": branch,
                    "detail": "Нечего коммитить — рабочая папка чиста."}
        # .env must never be committed even where it is not gitignored.
        if any(line.split()[-1].rstrip("/") == ".env" for line in dirty if line.split()):
            raise InvalidParams(
                "В изменениях есть .env — секреты не попадают в коммит. "
                "Добавьте .env в .gitignore или уберите файл."
            )
        count = len(dirty)
        commit_message = (message or "").strip() or (
            f"Автокоммит из панели: {count} изменений"
        )
        git("add", "-A")
        git("commit", "-m", commit_message)
        upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
        if upstream:
            git("push")
            pushed_to = upstream
        else:
            remote = (git("remote", check=False).splitlines() or [""])[0]
            if not remote:
                return {"committed": True, "pushed": False, "branch": branch,
                        "detail": "Коммит сделан, но пушить некуда — нет ни upstream, ни remote."}
            import subprocess as _sp

            proc = _sp.run(
                ["git", "-C", str(base), "push", "-u", remote, branch],
                capture_output=True, text=True, timeout=120,
            )
            if proc.returncode != 0:
                return {"committed": True, "pushed": False, "branch": branch,
                        "detail": f"Коммит сделан, пуш не прошёл: {(proc.stderr or proc.stdout).strip()[:250]}"}
            pushed_to = f"{remote}/{branch}"
        return {"committed": True, "pushed": True, "branch": branch,
                "pushed_to": pushed_to, "committed_files": count,
                "detail": f"Закоммичено {count}, отправлено в {pushed_to}."}

    def rpc_file_diff(self, workdir: str, path: str) -> dict[str, Any]:
        """Unified diff of one file: the newest checkpoint snapshot vs the
        live file. This is what the changes card opens when the owner
        clicks a changed file — the turn's edits, line-numbered."""
        import difflib as _difflib

        manager = self._checkpoint_manager()
        base = Path(workdir)
        target = (base / path).resolve(strict=False)
        try:
            target.relative_to(base.resolve())
        except ValueError as exc:
            raise InvalidParams("путь вне рабочей папки") from exc
        rel = target.relative_to(base.resolve()).as_posix()
        checkpoints = manager.list_checkpoints(base, limit=1)
        if not checkpoints:
            return {"diff": "", "has_base": False, "path": path}
        sha = checkpoints[0]["hash"]
        code, before, _ = manager._run(["show", f"{sha}:{rel}"], base)
        before_text = before if code == 0 else ""
        try:
            after_text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            after_text = ""
        diff = "\n".join(_difflib.unified_diff(
            before_text.splitlines(), after_text.splitlines(),
            fromfile=path, tofile=path, lineterm="",
        ))
        return {"diff": diff[:200000], "has_base": True, "path": path,
                "exists_before": code == 0}

    # ------------------------------------------------- checkpoints (desktop)

    def _checkpoint_manager(self):
        from reeve.core.checkpoints import CheckpointManager

        store = self._settings.resolve_storage_path().parent / "checkpoints" / "store"
        manager = CheckpointManager(store=store)
        if not manager.enabled():
            raise InvalidParams(f"Снимки недоступны: {manager.unsupported_reason()}")
        return manager

    def rpc_checkpoints_list(self, workdir: str) -> list[dict[str, Any]]:
        """Snapshots for a workdir, numbered like the CLI prints them (newest first)."""
        if not Path(workdir).is_dir():
            raise InvalidParams(f"Папка проекта не найдена: {workdir}")
        rows = self._checkpoint_manager().list_checkpoints(workdir)
        for number, row in enumerate(rows, 1):
            row["number"] = number
        return rows

    def rpc_checkpoints_pending(self, workdir: str, hash: str) -> dict[str, Any]:
        """What a whole-tree restore would write over — the honest confirm dialog."""
        manager = self._checkpoint_manager()
        known = next((r for r in manager.list_checkpoints(workdir) if r["hash"].startswith(hash)), None)
        if known is None:
            raise InvalidParams(f"Снимок «{hash}» не найден в этой папке")
        pending = manager.pending_overwrite(workdir, known["hash"])
        agent = manager.agent_written(workdir)
        return {
            "hash": known["hash"],
            "reason": known["reason"],
            "taken_at": known["taken_at"],
            "pending": sorted(pending) if pending is not None else [],
            "unknown": pending is None,
            "agent_files": sorted(name for name in (pending or []) if name in agent),
            "foreign_files": sorted(name for name in (pending or []) if name not in agent),
        }

    def rpc_checkpoints_rollback(
        self, workdir: str, hash: str, agent_only: bool = False
    ) -> dict[str, Any]:
        """Restore a snapshot; the safety snapshot keeps the rollback reversible."""
        manager = self._checkpoint_manager()
        known = next((r for r in manager.list_checkpoints(workdir) if r["hash"].startswith(hash)), None)
        if known is None:
            raise InvalidParams(f"Снимок «{hash}» не найден в этой папке")
        only = None
        if agent_only:
            pending = manager.pending_overwrite(workdir, known["hash"])
            agent = manager.agent_written(workdir)
            only = [name for name in (pending or []) if name in agent]
        back_to = manager.snapshot_before_restore(workdir, known["hash"])
        result = manager.restore(workdir, known["hash"], only=only)
        result["back_to"] = back_to
        return result

    def rpc_chat_new(self, workdir: str | None = None) -> dict[str, Any]:
        if workdir is not None and not Path(workdir).is_dir():
            raise InvalidParams(f"Папка проекта не найдена: {workdir}")
        return {"session_key": self._sessions.new_session(workdir)}

    def _require_provider(self) -> None:
        """Setup mode: no provider yet — the wizard is the way forward."""
        if not (self._settings.api_key and self._settings.base_url and self._settings.model):
            raise InvalidParams(
                "Провайдер не настроен — подключите модель в приложении "
                "(мастер настройки сохранит ключ и модель)."
            )

    def rpc_chat_send(self, text: str, session_id: str | None = None, stream: bool = False,
                      workdir: str | None = None, images: list[str] | None = None,
                      language: str | None = None, plan: bool = False) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise InvalidParams("text обязателен и не может быть пустым")
        if workdir is not None and not Path(workdir).is_dir():
            raise InvalidParams(f"Папка проекта не найдена: {workdir}")
        self._require_provider()
        parts = _validate_images(images)
        if plan:
            # A frozen turn: the directive prefixes the task; plan_only is
            # passed only when set so test doubles keep working unchanged.
            text = PLAN_DIRECTIVE + text.strip()
        if stream:
            turn_id = self._turns.start(
                text, session_id, workdir, images=parts, language=language,
                **({"plan_only": True} if plan else {}),
            )
            return {"turn_id": turn_id, "stream": True}
        result = self._sessions.send(text, session_id, workdir, images=parts,
                                     **({"plan_only": True} if plan else {}))
        return result

    def rpc_chat_poll(self, turn_id: str) -> dict[str, Any]:
        return self._turns.poll(turn_id)

    def rpc_jobs_proposals(self) -> list[dict[str, Any]]:
        """Pending model-proposed jobs for the owner's approval UI."""
        from reeve.scheduler.store import JobStore

        store = JobStore(self._settings.config.scheduler.path)
        return store.proposals()

    def rpc_jobs_approve(self, proposal_id: str) -> dict[str, Any]:
        from reeve.scheduler.store import JobStore

        store = JobStore(self._settings.config.scheduler.path)
        try:
            job = store.approve_proposal(proposal_id)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        return {"id": job.id, "name": job.name, "next_run_at": job.next_run_at}

    def rpc_jobs_reject(self, proposal_id: str) -> dict[str, Any]:
        from reeve.scheduler.store import JobStore

        store = JobStore(self._settings.config.scheduler.path)
        try:
            removed = store.reject_proposal(proposal_id)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        return {"rejected": removed.get("name", proposal_id)}

    def rpc_jobs_list(self) -> list[dict[str, Any]]:
        """The calendar as it is: name, schedule, enabled, last verdict —
        the owner sees the machine's plan in the sidebar, not via doctor."""
        from reeve.scheduler.store import JobStore, schedule_label

        store = JobStore(self._settings.config.scheduler.path)
        jobs = []
        for job in store.all():
            jobs.append({
                "id": job.id,
                "name": job.name,
                "schedule": schedule_label(job),
                "enabled": job.enabled,
                "one_shot": bool(job.run_at),
                "next_run_at": job.next_run_at,
                "last_run_at": job.last_run_at,
                "last_status": job.last_status,
                "last_error": job.last_error[:200],
            })
        return jobs

    def rpc_jobs_toggle(self, job_id: str, enabled: bool) -> dict[str, Any]:
        from reeve.scheduler.store import JobStore

        store = JobStore(self._settings.config.scheduler.path)
        try:
            job = store.set_enabled(job_id, enabled)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        return {"id": job.id, "name": job.name, "enabled": job.enabled, "next_run_at": job.next_run_at}

    def rpc_pending_list(self) -> list[dict[str, Any]]:
        """Staged memory writes waiting for the owner's review — the UI
        face of the engine's review-before-apply contract."""
        from reeve.pending import PendingStore
        from reeve.runtime import resolve_pending_dir

        store = PendingStore(self._settings.resolve_memory_dir(), base=resolve_pending_dir(self._settings))
        return [
            {
                "id": write.id,
                "file": write.file,
                "mode": write.mode,
                "session_id": write.session_id,
                "created_at": write.created_at,
                "diff": write.diff,
                "content_chars": len(write.content),
            }
            for write in store.list()
        ]

    def rpc_pending_resolve(self, write_id: str, approved: bool) -> dict[str, Any]:
        from reeve.pending import PendingError, PendingStore
        from reeve.runtime import resolve_pending_dir

        store = PendingStore(self._settings.resolve_memory_dir(), base=resolve_pending_dir(self._settings))
        try:
            write = store.approve(write_id) if approved else store.deny(write_id)
        except PendingError as exc:
            raise ValueError(str(exc)) from exc
        return {"id": write.id, "file": write.file, "applied": approved}

    # ------------------------------------------------------------- onboarding

    @staticmethod
    def _mask_secret(value: str) -> str:
        return f"{value[:4]}…{value[-2:]}" if len(value) > 8 else "•••"

    def rpc_setup_status(self) -> dict[str, Any]:
        """What the first-run wizard needs: is the provider configured,
        what's missing, where the .env lives. The key is masked or absent
        — it never travels to the renderer."""
        missing = [
            name for name, value in (
                ("REEVE_API_KEY", self._settings.api_key),
                ("REEVE_BASE_URL", self._settings.base_url),
                ("REEVE_MODEL", self._settings.model),
            ) if not value
        ]
        return {
            "provider_configured": not missing,
            "missing": missing,
            "env_path": str(self._settings.env_path) if self._settings.env_path else None,
            "model": self._settings.model,
            "base_url": self._settings.base_url,
            "key_masked": self._mask_secret(self._settings.api_key) if self._settings.api_key else "",
        }

    def rpc_setup_probe(self, base_url: str, api_key: str, model: str) -> dict[str, Any]:
        """Check the credentials the owner just typed — nothing is saved."""
        self._require_header_safe_key(api_key)
        from reeve.providers.openai_compat import OpenAICompatProvider

        provider = OpenAICompatProvider(
            base_url=base_url.strip().rstrip("/"),
            api_key=api_key.strip(),
            model=model.strip(),
            provider_name="setup",
        )
        reachable, detail = provider.ping()
        return {"ok": reachable, "detail": detail}

    @staticmethod
    def _require_header_safe_key(api_key: str) -> None:
        """HTTP headers are latin-1: a key with cyrillic or emoji in it can
        never ride the Authorization header — most likely not a key at all."""
        try:
            f"Bearer {api_key.strip()}".encode("latin-1")
        except UnicodeEncodeError as exc:
            raise InvalidParams(
                "Ключ содержит не-латинские символы — так не бывает: ключ из "
                "кабинета провайдера записан латиницей. Проверьте, что в поле "
                "попал именно ключ, а не пароль или заметка."
            ) from exc

    def rpc_setup_save(self, base_url: str, api_key: str, model: str) -> dict[str, Any]:
        """Persist the credentials to the .env the server runs on, and
        apply them in memory: new dialogs pick them up at once; dialogs
        with a running loop keep their provider until restart."""
        base_url = base_url.strip().rstrip("/")
        api_key = api_key.strip()
        model = model.strip()
        if not (base_url and api_key and model):
            raise InvalidParams("Нужны все три: адрес, ключ, модель")
        self._require_header_safe_key(api_key)
        if not self._settings.env_path:
            raise InvalidParams(
                "Файл .env не найден — создайте его рядом с config.toml и повторите"
            )
        from reeve.config import update_env_file

        update_env_file(self._settings.env_path, {
            "REEVE_API_KEY": api_key,
            "REEVE_BASE_URL": base_url,
            "REEVE_MODEL": model,
        })
        self._settings.api_key = api_key
        self._settings.base_url = base_url
        self._settings.model = model
        return {"saved": True, "env_path": str(self._settings.env_path), "model": model}

    def rpc_chat_interrupt(self, turn_id: str) -> dict[str, Any]:
        running = self._turns.interrupt(turn_id)
        return {"interrupted": True, "was_running": running}

    def rpc_chat_steer(self, turn_id: str, text: str) -> dict[str, Any]:
        """Mid-turn guidance for a running turn (idle → rejected: send a
        normal message instead)."""
        if not isinstance(turn_id, str) or not turn_id:
            raise InvalidParams("turn_id обязателен")
        if not isinstance(text, str) or not text.strip():
            raise InvalidParams("text обязателен и не может быть пустым")
        return self._turns.steer(turn_id, text)

    def rpc_chat_events_since(self, session_key: str, last_seen: int = 0) -> dict[str, Any]:
        """Replay window for a reconnecting client: missed events + watermark."""
        if not isinstance(last_seen, int) or last_seen < 0:
            raise InvalidParams("last_seen — неотрицательное целое")
        return self._sessions.events_since(session_key, last_seen)

    def rpc_chat_current_turn(self, session_key: str) -> dict[str, Any]:
        """The running turn of a session (for a reloaded client to re-attach)."""
        return self._turns.current_turn(session_key)

    def rpc_chat_events_history(self, session_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """Past tool events from storage — the feed fallback when the ring
        is empty (a server restart wipes the in-memory ring; the audit
        trail does not)."""
        events = self._storage.get_tool_events(session_id)[-limit:]
        return [
            {
                "tool": event.tool_name,
                "status": event.status,
                "duration_ms": event.duration_ms or 0,
                "at": round((event.duration_ms or 0) / 1000, 1),
                "brief": "",
                "result": event.result[:2000],
                "seq": index + 1,
            }
            for index, event in enumerate(events)
        ]

    def rpc_chat_open_requests(self) -> list[dict[str, Any]]:
        """Still-pending guard approvals (a restarted client re-renders cards)."""
        return self._sessions.open_requests()

    def rpc_chat_heartbeat(self, session_key: str, seconds: int = 0) -> dict[str, Any]:
        """Arm/disarm the idle re-entry prompt for a dialog (0 = off)."""
        if not isinstance(seconds, int) or seconds < 0:
            raise InvalidParams("seconds — неотрицательное целое (0 = выключить)")
        return self._turns.arm_heartbeat(session_key, seconds)

    def rpc_chat_loop(self, session_key: str, seconds: int = 0) -> dict[str, Any]:
        """Arm/disarm the self-paced wakeup loop for a dialog (0 = off)."""
        if not isinstance(seconds, int) or seconds < 0:
            raise InvalidParams("seconds — неотрицательное целое (0 = выключить)")
        return self._turns.arm_loop(session_key, seconds)

    def rpc_chat_btw(self, session_key: str, question: str) -> dict[str, Any]:
        """A side question about the dialog: answered on a transient fork,
        the main transcript untouched; usage lands in the session's turns."""
        if not isinstance(session_key, str) or not session_key:
            raise InvalidParams("session_key обязателен")
        if not isinstance(question, str) or not question.strip():
            raise InvalidParams("question обязателен и не может быть пустым")
        loop = self._sessions.btw_context(session_key)
        if loop is None:
            raise InvalidParams(f"Сессия «{session_key}» не найдена")
        from reeve.core.side_question import answer_side_question

        # The snapshot rides beside a running turn: copy now, the trim in
        # the fork drops a mid-turn tail (that is why it exists). No lock —
        # /btw answers while the main turn works, that is its point.
        answer = answer_side_question(
            self._settings,
            list(loop._transcript),
            question,
            workdir=getattr(loop, "_workdir", None),
            enabled=list(getattr(loop, "_enabled", []) or []),
        )
        # Honest accounting without messages: the spend joins the session's
        # turn history, the dialog itself stays byte-identical.
        real = getattr(loop, "session_id", None)
        if real:
            from reeve.storage import TurnRecord

            self._storage.add_turn(
                real,
                TurnRecord(
                    input_tokens=answer.input_tokens,
                    output_tokens=answer.output_tokens,
                    total_tokens=answer.total_tokens,
                    api_calls=answer.api_calls,
                    completed=answer.completed,
                    exit_reason="btw",
                    seconds=0.0,
                ),
            )
        return {
            "answer": answer.answer,
            "completed": answer.completed,
            "usage": {
                "input_tokens": answer.input_tokens,
                "output_tokens": answer.output_tokens,
                "total_tokens": answer.total_tokens,
            },
        }

    def rpc_chat_goal(
        self,
        session_key: str,
        outcome: str = "",
        verification: str = "",
        stop_when: str = "",
        budget: int = 20,
        pause: bool = False,
    ) -> dict[str, Any]:
        """Arm/inspect/pause the goal contract for a dialog.

        With `outcome` — arm (verification gate required). Without it —
        return the current state; `pause=true` pauses a running goal.
        """
        if not isinstance(session_key, str) or not session_key:
            raise InvalidParams("session_key обязателен")
        if outcome.strip():
            if not verification.strip():
                raise InvalidParams(
                    "verification обязателен — гейт-команда даёт проверяемый "
                    "критерий выполнения (без него судья решает по наитию)"
                )
            loop = self._turns._sessions.peek_loop(session_key, None)
            workdir = getattr(loop, "_workdir", None)
            return self._turns.arm_goal(
                session_key,
                outcome=outcome,
                verification=verification,
                stop_when=stop_when,
                budget=budget,
                workdir=workdir,
            )
        if pause:
            self._turns.pause_goal(session_key)
        return self._turns.goal_state(session_key)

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

    def rpc_sessions_messages(
        self, session_id: str, limit: int = 40, before_seq: int | None = None
    ) -> dict[str, Any]:
        """A window of one session's messages (desktop opens a past dialog).

        The window is the LAST `limit` messages — or, with `before_seq`,
        the chunk immediately before that anchor («показать раньше»).
        `has_more` says whether older ones remain, so the button knows
        when to retire."""
        if not self._storage.session_exists(session_id):
            raise InvalidParams(f"Сессия «{session_id}» не найдена")
        window = max(1, min(int(limit), 200))
        rows = self._storage.get_messages(
            session_id, before_seq=before_seq, limit=window + 1
        )
        has_more = len(rows) > window
        if has_more:
            rows = rows[1:]  # the extra row only proved there is more
        return {
            "messages": [
                {
                    "role": message.role,
                    "content": message.content or "",
                    "seq": message.seq,
                    # Attached images ride back as data-URLs: the owner sees in
                    # the dialog what they sent (local server, local payload).
                    "images": [part.data_url() for part in (message.images or [])] or None,
                }
                for message in rows
                if message.role != "system"
            ],
            "has_more": has_more,
        }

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

    def rpc_chat_compact(self, session_id: str | None = None) -> dict[str, Any]:
        try:
            return self._sessions.compact_session(session_id)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from exc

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
        # The shared gate (cli.py starts its watchdog on the same object).
        gate = dispatcher.gate

        def do_POST(self):  # noqa: N802 — stdlib naming
            if self.path == "/v1/chat/completions":
                self._openai_chat_completions()
                return
            if self.path != "/rpc":
                self._write_json(404, {"error": "только POST /rpc и /v1/chat/completions"})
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
            except CloudAuthRequired as exc:
                # The reeve-cloud gate: an honest structured denial, not a
                # generic 500 — the desktop login screen keys off data.
                snapshot = exc.snapshot.to_dict()
                self._write_json(200, _error_envelope(
                    request_id, CLOUD_AUTH_REQUIRED, exc.snapshot.message,
                    data={"authRequired": True, **snapshot},
                ))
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
            GET /v1/models — the OpenAI-compatible model listing.
            """
            parsed = urlsplit(self.path)
            if parsed.path == "/v1/models":
                self._openai_models()
                return
            if parsed.path != "/file":
                self._write_json(404, {"error": "только GET /file, /v1/models и POST /rpc"})
                return
            query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
            token = settings.config.server.token
            if token and query.get("token") != token:
                self._write_json(401, {"error": "требуется токен"})
                return
            if settings.config.server.require_cloud and not dispatcher.gate.authorized:
                denial = dispatcher.gate.denial()
                self._write_json(401, {"error": denial.snapshot.message, "authRequired": True})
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

        def _openai_auth_ok(self) -> bool:
            """The OpenAI surface shares the server token; a configured
            server refuses bearer-less clients (fail closed)."""
            token = settings.config.server.token
            if not token:
                return True  # no token configured — local-only server, as /rpc
            return self.headers.get("Authorization", "") == f"Bearer {token}"

        def _cloud_gate_ok(self) -> bool:
            """OpenAI paths die behind the reeve-cloud gate too — an
            honest structured 401, not a pretend model error."""
            if not settings.config.server.require_cloud or dispatcher.gate.authorized:
                return True
            denial = dispatcher.gate.denial()
            self._write_json(401, {"error": {
                "message": denial.snapshot.message,
                "type": "cloud_auth",
                "authRequired": True,
                "code": "cloud_auth_required",
            }})
            return False

        @staticmethod
        def _fingerprint_session_id(body: dict[str, Any]) -> str:
            """A stable session id for header-less OpenAI clients.

            The same client (same system prompt + first user message shape)
            resumes the same dialog instead of forking a new one per call —
            the engine's session-continuity mechanic.
            """
            import hashlib

            first_user = next(
                (m.get("content") for m in body.get("messages", []) if m.get("role") == "user"),
                "",
            )
            system = next(
                (m.get("content") for m in body.get("messages", []) if m.get("role") == "system"),
                "",
            )
            basis = f"{str(system)[:500]}|{str(first_user)[:300]}"
            return "oa-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]

        def _openai_models(self) -> None:
            if not self._openai_auth_ok():
                self._write_json(401, {"error": {"message": "требуется токен", "type": "auth"}})
                return
            if not self._cloud_gate_ok():
                return
            model = self._settings_ref().model
            self._write_json(200, {
                "object": "list",
                "data": [{"id": model, "object": "model", "owned_by": "reeve"}],
            })

        def _openai_chat_completions(self) -> None:
            """POST /v1/chat/completions — any OpenAI client drives the agent.

            The LAST user message becomes the turn text (reeve manages its
            own context); session continuity rides the X-Reeve-Session-Id
            header or the fingerprint fallback. Non-streaming only: the
            desktop keeps its own live channel.
            """
            if not self._openai_auth_ok():
                self._write_json(401, {"error": {"message": "требуется токен", "type": "auth"}})
                return
            if not self._cloud_gate_ok():
                return
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"")
                messages = body["messages"]
                if not isinstance(messages, list) or not messages:
                    raise KeyError("messages")
            except (json.JSONDecodeError, KeyError, TypeError):
                self._write_json(400, {"error": {"message": "ждётся {messages: [...]}",
                                                 "type": "invalid_request_error"}})
                return
            if body.get("stream"):
                self._write_json(400, {"error": {"message": "stream не поддерживается — "
                                                            "пользуйтесь десктопным каналом",
                                                 "type": "invalid_request_error"}})
                return
            turn_text = next(
                (str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"),
                "",
            )
            if not turn_text.strip():
                self._write_json(400, {"error": {"message": "в messages нет пользовательского текста",
                                                 "type": "invalid_request_error"}})
                return
            session_id = self.headers.get("X-Reeve-Session-Id") or self._fingerprint_session_id(body)
            try:
                result = dispatcher._sessions.send(turn_text, session_id, None)
            except Exception as exc:  # noqa: BLE001 — an OpenAI error shape, not a traceback
                self._write_json(500, {"error": {"message": str(exc), "type": "server_error"}})
                return
            usage = result.get("usage") or {}
            model = self._settings_ref().model
            self._write_json(200, {
                "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                "object": "chat.completion",
                "model": model,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": result.get("reply", "")},
                    "finish_reason": "stop" if result.get("completed") else "length",
                }],
                "usage": {
                    "prompt_tokens": usage.get("input_tokens", 0),
                    "completion_tokens": usage.get("output_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                },
            })

        def _settings_ref(self):
            return settings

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


def _error_envelope(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


class RpcServer(ThreadingHTTPServer):
    daemon_threads = True
    # SO_REUSEADDR: a restart minutes after traffic used to die on bind —
    # every closed client connection leaves a TIME_WAIT on the port, and
    # without the flag each one blocks it for its full minute. A LIVE
    # competitor still fails loudly with EADDRINUSE: the flag forgives
    # only the corpse sockets, never an active listener.
    allow_reuse_address = True

    def __init__(self, settings: Settings, host: str | None = None, port: int | None = None) -> None:
        server_config = settings.config.server
        # Explicit 0 means "pick an ephemeral port" — `or` would swallow it.
        handler_cls = make_handler(settings)
        super().__init__(
            (host if host is not None else server_config.host,
             port if port is not None else server_config.port),
            handler_cls,
        )
        # cli.py validates at startup and runs the watchdog on this gate —
        # the same instance every request consults.
        self.gate = handler_cls.gate


def serve(settings: Settings, host: str | None = None, port: int | None = None) -> RpcServer:
    """Create (not start) the server — the caller runs serve_forever()."""
    return RpcServer(settings, host, port)
