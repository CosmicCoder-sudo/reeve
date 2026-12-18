"""Local JSON-RPC server for desktop clients (M3).

JSON-RPC 2.0 over HTTP on a single endpoint (POST /rpc), stdlib
ThreadingHTTPServer — no extra dependencies. Binds to localhost by
default; an optional `[server] token` gates it with a Bearer header.

The desktop client IS present but cannot press y/N in a terminal, so the
guard runs in interactive mode with a deny-all confirm: risky actions are
refused with the usual explanation to the model. Writes inside the
working folder stay free, as everywhere.

Methods:
  ping                     → {version, model, provider}
  chat.send                → {reply, session_id, usage, completed, exit_reason}
  sessions.search          → full-text hits over past sessions
  sessions.list            → recent sessions
  usage.summary            → token totals for one session
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from reeve import __version__
from reeve.approval import Mode
from reeve.config import Settings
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

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._loops: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._registry_lock = threading.Lock()

    def send(self, text: str, session_id: str | None) -> dict[str, Any]:
        loop, lock = self._get(session_id)
        with lock:
            result = loop.run(text)
            real = loop.session_id
            if real and real not in self._loops:
                # Alias the actual session id to the same loop and lock.
                self._loops[real] = loop
                self._locks[real] = lock
        return {
            "reply": result.final_text,
            "session_id": result.session_id,
            "completed": result.completed,
            "exit_reason": result.exit_reason,
            "usage": {
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
                "total_tokens": result.usage.total_tokens,
            },
        }

    def _get(self, session_id: str | None):
        with self._registry_lock:
            key = session_id or "default"
            if key not in self._loops:
                # Desktop cannot press y/N: risky actions are auto-denied.
                self._loops[key] = build_loop(
                    self._settings, Mode.INTERACTIVE, confirm=lambda question: False
                )
                self._locks[key] = threading.Lock()
            return self._loops[key], self._locks[key]


class RpcDispatcher:
    """Maps JSON-RPC method names to handlers; handlers raise ValueError for bad params."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        from reeve.storage import Storage

        self._storage = Storage(settings.resolve_storage_path())
        self._sessions = SessionRegistry(settings)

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

    def rpc_chat_send(self, text: str, session_id: str | None = None) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise InvalidParams("text обязателен и не может быть пустым")
        return self._sessions.send(text, session_id)

    def rpc_sessions_search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        hits = self._storage.search_sessions(query, limit=limit)
        return [asdict(hit) for hit in hits]

    def rpc_sessions_list(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._storage.recent_sessions(limit=limit)

    def rpc_sessions_messages(self, session_id: str, limit: int = 30) -> list[dict[str, Any]]:
        """Recent messages of one session (desktop opens a past dialog)."""
        if not self._storage.session_exists(session_id):
            raise InvalidParams(f"Сессия «{session_id}» не найдена")
        messages = self._storage.get_messages(session_id)
        return [
            {"role": message.role, "content": message.content or ""}
            for message in messages
            if message.role != "system"
        ][-limit:]

    def rpc_usage_summary(self, session_id: str) -> dict[str, Any]:
        if not self._storage.session_exists(session_id):
            raise InvalidParams(f"Сессия «{session_id}» не найдена")
        return self._storage.session_usage(session_id)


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
