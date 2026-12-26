"""MCP client: external tools over the standard protocol (stdio transport).

MCP is the open protocol for external tool servers — filesystem, git,
browsers, databases, home automation; a stdio server is a subprocess
speaking JSON-RPC 2.0 lines over stdin/stdout. The client here keeps it
minimal and dependency-free: initialize handshake, tools/list,
tools/call, newline framing with a select deadline, notifications skipped.

Trust model: an MCP server is *external code the owner configured* — its
tools are registered into the same registry and every call passes the
same approval gate as a native tool. A dead server yields an honest
error text and reconnects on the next call; nothing a server does can
crash the turn.
"""

from __future__ import annotations

import atexit
import json
import os
import select
import subprocess
import time
from pathlib import Path
from typing import Any, Callable
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
HANDSHAKE_TIMEOUT = 10.0
CALL_TIMEOUT = 120.0
MAX_SERVERS_ALIVE = 8


class McpError(Exception):
    """The MCP server is unreachable or answered with an error."""


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


import signal  # noqa: E402  (used by _kill_tree above)


class McpClient:
    """One stdio MCP server per client; requests are line-framed JSON-RPC."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        *,
        cwd: Path | None = None,
        handshake_timeout: float = HANDSHAKE_TIMEOUT,
    ) -> None:
        self.name = name
        self._command = command
        self._args = list(args)
        self._cwd = Path(cwd).expanduser() if cwd else None
        self._handshake_timeout = float(handshake_timeout)
        self._proc: subprocess.Popen | None = None
        self._buffer = b""
        self._seq = 0
        self._tools: list[dict[str, Any]] | None = None
        # elicitation/create handler: params → result dict ({action, content}).
        # None → the client declines honestly so the server is never wedged.
        self.elicitation: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        atexit.register(self.close)

    # ------------------------------------------------------------------ API

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def list_tools(self, *, force: bool = False) -> list[dict[str, Any]]:
        """tools/list (cached after the first success)."""
        if self._tools is not None and not force:
            return self._tools
        self._ensure()
        response = self._request("tools/list", {}, self._handshake_timeout)
        tools = response.get("tools")
        self._tools = tools if isinstance(tools, list) else []
        return self._tools

    def call_tool(self, tool: str, arguments: dict[str, Any]) -> str:
        """tools/call; returns the text content, raises McpError honestly."""
        self._ensure()
        response = self._request("tools/call", {"name": tool, "arguments": arguments}, CALL_TIMEOUT)
        if response.get("isError"):
            raise McpError(_content_text(response) or "сервер вернул ошибку вызова")
        return _content_text(response) or "(пустой результат)"

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            _kill_tree(proc)

    # ------------------------------------------------------------ internals

    def _ensure(self) -> None:
        if self.alive:
            return
        if self._proc is not None:
            self.close()  # drop the dead one before respawning
        self._buffer = b""
        try:
            self._proc = subprocess.Popen(
                [self._command, *self._args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=str(self._cwd) if self._cwd else None,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise McpError(f"MCP-сервер «{self.name}» не запускается ({exc.__class__.__name__}).") from exc
        try:
            response = self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "reeve", "version": "1.0"},
                },
                self._handshake_timeout,
            )
        except McpError:
            self.close()
            raise
        # The initialized notification has no id and expects no reply.
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None
        self._seq += 1
        request_id = self._seq
        line = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            ensure_ascii=False,
        )
        deadline = time.monotonic() + timeout
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpError(f"MCP-сервер «{self.name}» не принимает запросы.") from exc
        # Epoll-based wait (no FD_SETSIZE limit): the process accumulates
        # many open fds (storage anchors, leaked views), and plain
        # select() breaks past 1024.
        selector = select.epoll()
        selector.register(self._proc.stdout.fileno(), select.EPOLLIN)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise McpError(f"MCP-сервер «{self.name}» не ответил за {int(timeout)} с.")
                events = selector.poll(timeout=remaining)
                if not events:
                    continue
                chunk = os.read(self._proc.stdout.fileno(), 65536)
                if not chunk:
                    raise McpError(f"MCP-сервер «{self.name}» закрыл поток вывода.")
                self._buffer += chunk
                while b"\n" in self._buffer:
                    raw, _, self._buffer = self._buffer.partition(b"\n")
                    if not raw.strip():
                        continue
                    try:
                        message = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
                        continue  # a stray non-JSON line is skipped, not fatal
                    if message.get("method") and message.get("id") is not None:
                        # A server→client REQUEST: the protocol requires an
                        # answer, silence would wedge the server mid-call.
                        self._serve_server_request(message)
                        continue
                    if message.get("id") != request_id:
                        continue  # notifications and other ids are not ours
                    if "error" in message:
                        raise McpError(str(message["error"].get("message", "ошибка сервера"))[:300])
                    return message.get("result") or {}
        finally:
            selector.close()

    def _serve_server_request(self, message: dict[str, Any]) -> None:
        """Answer a server→client request. elicitation/create goes to the
        platform's ask callback (None → an honest decline); roots/list
        is an empty set; anything else is a polite -32601 so the server
        never waits forever."""
        assert self._proc is not None and self._proc.stdin is not None
        request_id = message.get("id")
        method = str(message.get("method", ""))
        if method == "elicitation/create":
            params = message.get("params") or {}
            if self.elicitation is not None:
                try:
                    result = dict(self.elicitation(params))
                except Exception:  # noqa: BLE001 — a broken ask renders as decline
                    result = {"action": "decline"}
            else:
                result = {"action": "decline"}
            payload = {"jsonrpc": "2.0", "id": request_id, "result": result}
        elif method == "roots/list":
            payload = {"jsonrpc": "2.0", "id": request_id, "result": {"roots": []}}
        else:
            payload = {"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32601, "message": f"MCP-клиент не поддерживает {method}"}}
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass  # the connection is dying; the outer loop will notice


def _content_text(response: dict[str, Any]) -> str:
    """Join the text parts of a tools/call result."""
    parts = response.get("content")
    texts: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "\n".join(texts).strip()


# Shared per-process client cache: one subprocess per configured server,
# reused across registry assemblies (doctor builds several).
_clients: dict[tuple[str, tuple[str, ...], str | None], McpClient] = {}


def get_client(name: str, command: str, args: list[str], cwd: Path | None) -> McpClient:
    key = (command, tuple(args), str(cwd) if cwd else None)
    if key not in _clients:
        _clients[key] = McpClient(name, command, args, cwd=cwd)
    return _clients[key]


def close_all_clients() -> None:
    for client in list(_clients.values()):
        client.close()
    _clients.clear()


atexit.register(close_all_clients)
