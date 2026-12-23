"""MCP over Streamable HTTP: remote tool servers without a child process.

Same surface as the stdio client (`list_tools` cached, `call_tool`,
honest `McpError`s) over plain POST-per-request JSON-RPC — no SDK, no
streaming. The MCP session id response header is captured on the
initialize handshake and replayed on every request. Auth is static:
configured headers with `${VAR}` values interpolated from the
environment (an unresolved variable fails closed before any HTTP —
missing credentials must not masquerade as a server error). 401/403 is
a credentials rejection: refused honestly, never retried blind.

Deferred on purpose: full OAuth flows and SSE-only transports (a
server that answers with an event stream gets an honest «SSE-транспорт
пока не поддерживается»).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from reeve.mcp.client import McpError

PROTOCOL_VERSION = "2024-11-05"
OPEN_TIMEOUT = 15.0
CALL_TIMEOUT = 120.0
UNRESOLVED_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")


def interpolate_env(text: str) -> str:
    """`${VAR}` → the environment value; unresolved stays visible for the
    fail-closed check, never silently empty."""
    return UNRESOLVED_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)), text)


def missing_credentials(headers: dict[str, str]) -> list[str]:
    """Header values that still reference an unknown variable."""
    problems = []
    for key, value in headers.items():
        match = UNRESOLVED_RE.search(value)
        if match:
            problems.append(f"{key}: переменная {match.group(1)} не задана в окружении")
    return problems


class McpHttpClient:
    """One remote MCP server per client; requests are POST-per-call JSON-RPC."""

    def __init__(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        open_timeout: float = OPEN_TIMEOUT,
    ) -> None:
        self.name = name
        self._url = url
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise McpError(f"MCP-сервер «{name}»: url должен быть http(s)-адресом.")
        self._raw_headers = dict(headers or {})
        self._open_timeout = float(open_timeout)
        self._session_id: str | None = None
        self._tools: list[dict[str, Any]] | None = None
        self._seq = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ API

    @property
    def alive(self) -> bool:
        """A remote server needs no spawn — it is as alive as the network."""
        return True

    def list_tools(self, *, force: bool = False) -> list[dict[str, Any]]:
        if self._tools is not None and not force:
            return self._tools
        response = self._request("tools/list", {}, self._open_timeout)
        tools = response.get("tools")
        self._tools = tools if isinstance(tools, list) else []
        return self._tools

    def call_tool(self, tool: str, arguments: dict[str, Any]) -> str:
        response = self._request("tools/call", {"name": tool, "arguments": arguments}, CALL_TIMEOUT)
        if response.get("isError"):
            raise McpError(_content_text(response) or "сервер вернул ошибку вызова")
        return _content_text(response) or "(пустой результат)"

    def close(self) -> None:
        self._session_id = None
        self._tools = None

    # ------------------------------------------------------------ internals

    def _headers(self) -> dict[str, str]:
        headers = {key: interpolate_env(value) for key, value in self._raw_headers.items()}
        unresolved = missing_credentials(headers)
        if unresolved:
            # Fail closed BEFORE any HTTP: a missing token must not look
            # like a server-side error (and must not leak in a request).
            raise McpError(
                f"MCP-сервер «{self.name}»: не хватает учётных данных — "
                + "; ".join(unresolved)
                + ". Задайте переменные в .env и перезапустите."
            )
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        with self._lock:
            return self._request_locked(method, params, timeout)

    def _request_locked(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._seq += 1
        request_id = self._seq
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        try:
            headers.update(self._headers())
        except McpError:
            raise
        body = json.dumps(payload, ensure_ascii=False)
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        # A couple of attempts: the transport errors honestly but one
        # immediate retry absorbs half-open connection pools.
        for attempt in range(2):
            try:
                with httpx.Client(timeout=timeout) as client:
                    response = client.post(self._url, content=body, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.3)
                continue
            if response.status_code in (401, 403):
                # Credentials rejected — never retried blind.
                raise McpError(
                    f"MCP-сервер «{self.name}»: доступ отвергнут ({response.status_code}). "
                    "Проверьте headers/токен в config.toml и значение в .env."
                )
            if response.status_code == 404 and method != "initialize":
                self._session_id = None  # the server lost the session — re-handshake
                return self._initialize_and_retry(method, params, timeout)
            if response.status_code >= 400:
                raise McpError(
                    f"MCP-сервер «{self.name}»: HTTP {response.status_code}"
                    + (f" — {response.text[:200]}" if response.text else "")
                )
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" in content_type:
                raise McpError(
                    f"MCP-сервер «{self.name}» отвечает SSE-потоком — такой транспорт "
                    "пока не поддерживается; используйте сервер с обычным JSON-ответом."
                )
            session = response.headers.get("mcp-session-id")
            if session:
                self._session_id = session
            try:
                message = json.loads(response.content.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise McpError(f"MCP-сервер «{self.name}» вернул не-JSON ответ.") from exc
            if message.get("id") != request_id:
                # A notification or a mismatched id — nothing for us.
                return {}
            if "error" in message:
                error = message["error"]
                code = error.get("code")
                text = str(error.get("message", "ошибка сервера"))[:300]
                if code == -32601 and method == "notifications/initialized":
                    return {}
                if code == -32601 and self._session_id:
                    # Unknown session: the server restarted — re-handshake once.
                    self._session_id = None
                    return self._initialize_and_retry(method, params, timeout)
                raise McpError(text)
            return message.get("result") or {}
        raise McpError(f"MCP-сервер «{self.name}» недоступен ({last_error.__class__.__name__}).")

    def _initialize_and_retry(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Handshake again (session lost or first call), then the request."""
        self._seq += 1
        init_id = self._seq
        payload = {
            "jsonrpc": "2.0",
            "id": init_id,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "reeve", "version": "1.0"},
            },
        }
        body = json.dumps(payload, ensure_ascii=False)
        headers = self._headers()
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("Accept", "application/json, text/event-stream")
        try:
            with httpx.Client(timeout=timeout) as client:
                response = client.post(self._url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise McpError(f"MCP-сервер «{self.name}» недоступен ({exc.__class__.__name__}).") from exc
        if response.status_code in (401, 403):
            raise McpError(
                f"MCP-сервер «{self.name}»: доступ отвергнут ({response.status_code}). "
                "Проверьте headers/токен в config.toml и значение в .env."
            )
        if response.status_code >= 400:
            raise McpError(
                f"MCP-сервер «{self.name}»: рукопожатие не удалось (HTTP {response.status_code})."
            )
        session = response.headers.get("mcp-session-id")
        if session:
            self._session_id = session
        try:
            json.loads(response.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            pass  # the handshake result carries nothing we need beyond the session id
        if method == "initialize":
            return {}
        headers = self._headers()
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("Accept", "application/json, text/event-stream")
        retry_body = json.dumps(
            {"jsonrpc": "2.0", "id": init_id + 1, "method": method, "params": params},
            ensure_ascii=False,
        )
        try:
            with httpx.Client(timeout=timeout) as client:
                response = client.post(self._url, content=retry_body, headers=headers)
        except httpx.HTTPError as exc:
            raise McpError(f"MCP-сервер «{self.name}» недоступен ({exc.__class__.__name__}).") from exc
        if response.status_code >= 400:
            raise McpError(
                f"MCP-сервер «{self.name}»: HTTP {response.status_code} после повторного рукопожатия."
            )
        try:
            message = json.loads(response.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise McpError(f"MCP-сервер «{self.name}» вернул не-JSON ответ.") from exc
        if "error" in message:
            raise McpError(str(message["error"].get("message", "ошибка сервера"))[:300])
        return message.get("result") or {}


def _content_text(response: dict[str, Any]) -> str:
    parts = response.get("content")
    texts: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "\n".join(texts).strip()
