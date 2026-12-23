"""MCP OAuth device flow (RFC 8628): remote servers that need a login.

The owner starts a login ONCE from the CLI: `reeve mcp login <server>`
asks the authorization server for a device code, prints the URL + code,
the owner opens them anywhere and approves — the client polls for the
token, which lands in a 0600 file next to the database. From then on
the HTTP client attaches `Authorization: Bearer <token>` automatically
and refreshes it when expired (a refresh token rotates it in place).

Deliberately minimal, RFC 8628 + RFC 8414 discovery only: no PKCE
browser flow, no dynamic client registration. The device grant is the
flow that works headless — exactly what a local agent needs. A failure
is honest and names the next step (`reeve mcp login <server>`).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from reeve.mcp.client import McpError

DISCOVERY_TIMEOUT = 15.0
DEVICE_TIMEOUT = 30.0
POLL_TIMEOUT = 300.0


def token_store_path(cache_dir: Path, server: str) -> Path:
    return Path(cache_dir) / f"mcp-token-{server}.json"


class TokenStore:
    """One JSON file per server, 0600: {access_token, refresh_token,
    expires_at, token_type}. Corrupt/missing → empty (a login is due)."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def load(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and data.get("access_token") else None
        except (OSError, ValueError):
            return None

    def save(self, token: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(token, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self._path)

    def clear(self) -> None:
        try:
            self._path.unlink()
        except OSError:
            pass


def discover_endpoints(server_url: str, *, get_json: Callable2 | None = None) -> dict[str, str]:
    """RFC 8414: the authorization server metadata from the well-known
    path of the MCP server's origin. `get_json` is the injectable seam."""
    origin = f"{urlsplit(server_url).scheme}://{urlsplit(server_url).netloc}"
    well_known = f"{origin}/.well-known/oauth-authorization-server"
    fetch = get_json or _default_get_json
    meta = fetch(well_known)
    device = meta.get("device_authorization_endpoint")
    token = meta.get("token_endpoint")
    if not device or not token:
        raise McpError(
            f"Сервер авторизации {origin} не объявил device-flow конечные точки — "
            "этот провайдер не поддерживает вход без браузера."
        )
    return {"device": device, "token": token}


def _default_get_json(url: str) -> dict[str, Any]:
    try:
        response = httpx.get(url, timeout=DISCOVERY_TIMEOUT, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise McpError(f"Метаданные авторизации недоступны ({exc.__class__.__name__}).") from exc
    if response.status_code >= 400:
        raise McpError(f"Метаданные авторизации: HTTP {response.status_code}.")
    try:
        return response.json()
    except ValueError as exc:
        raise McpError("Метаданные авторизации — не JSON.") from exc


class DeviceFlowLogin:
    """One interactive login: device code → owner approves → tokens."""

    def __init__(
        self,
        *,
        client_id: str,
        device_endpoint: str,
        token_endpoint: str,
        scope: str = "",
        post_form: Callable2 | None = None,
        prompt: Callable[[str, str], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client_id = client_id
        self._device_endpoint = device_endpoint
        self._token_endpoint = token_endpoint
        self._scope = scope
        # The HTTP seam: POST form-encoded, returns parsed JSON.
        self._post_form = post_form or _default_post_form
        self._prompt = prompt or _default_prompt
        self._sleep = sleep

    def run(self) -> dict[str, Any]:
        device = self._post_form(
            self._device_endpoint,
            {"client_id": self._client_id, **({"scope": self._scope} if self._scope else {})},
        )
        verification = str(device.get("verification_uri", "")).strip()
        code = str(device.get("user_code", "")).strip()
        if not verification or not code:
            raise McpError("Сервер авторизации не вернул verification_uri/user_code.")
        interval = max(float(device.get("interval", 5)), 1.0)
        self._prompt(
            f"Откройте в браузере: {verification}\nВведите код: {code}",
            "Жду подтверждения на стороне сервера авторизации…",
        )
        deadline = time.monotonic() + POLL_TIMEOUT
        while time.monotonic() < deadline:
            self._sleep(interval)
            token = self._post_form(
                self._token_endpoint,
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": str(device.get("device_code", "")),
                    "client_id": self._client_id,
                },
                ok_errors={"authorization_pending", "slow_down"},
            )
            if token is not None:
                return self._normalize(token)
        raise McpError(
            "Вход не завершён за отведённое время — запустите reeve mcp login ещё раз."
        )

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        token = self._post_form(
            self._token_endpoint,
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._client_id,
            },
        )
        if token is None:
            raise McpError("Сервер авторизации отклонил refresh_token — нужен повторный вход.")
        return self._normalize(token, carried_refresh=refresh_token)

    def _normalize(self, token: dict[str, Any], *, carried_refresh: str | None = None) -> dict[str, Any]:
        expires_in = token.get("expires_in")
        normalized: dict[str, Any] = {
            "access_token": token.get("access_token", ""),
            "token_type": token.get("token_type", "Bearer"),
            "refresh_token": token.get("refresh_token") or carried_refresh or "",
        }
        if isinstance(expires_in, (int, float)):
            normalized["expires_at"] = time.time() + float(expires_in) - 60.0  # a minute of margin
        if not normalized["access_token"]:
            raise McpError("Сервер авторизации не вернул access_token.")
        return normalized


def ensure_bearer_token(
    store: TokenStore,
    *,
    client_id: str,
    scope: str = "",
    server_url: str = "",
) -> str:
    """A valid access token from the store; an expired one refreshes in
    place; an absent one refuses with the login command named."""
    cached = store.load()
    if cached:
        if float(cached.get("expires_at", 0)) > time.time() or not cached.get("refresh_token"):
            return str(cached["access_token"])
        endpoints = discover_endpoints(server_url)
        flow = DeviceFlowLogin(
            client_id=client_id,
            device_endpoint=endpoints["device"],
            token_endpoint=endpoints["token"],
            scope=scope,
            prompt=lambda _main, _note: None,  # a refresh is headless
        )
        token = flow.refresh(str(cached["refresh_token"]))
        store.save(token)
        return str(token["access_token"])
    raise McpError(
        f"Сервер требует вход: выполните reeve mcp login (device-flow, "
        "код подтвердите в браузере) — после этого инструмент заработает."
    )


def _default_post_form(url: str, fields: dict[str, str], *, ok_errors: set[str] | None = None) -> dict[str, Any] | None:
    try:
        response = httpx.post(url, data=fields, timeout=DEVICE_TIMEOUT, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise McpError(f"Сервер авторизации недоступен ({exc.__class__.__name__}).") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise McpError("Сервер авторизации вернул не-JSON.") from exc
    if response.status_code >= 400:
        error = str(payload.get("error", ""))
        if ok_errors and error in ok_errors and response.status_code == 400:
            return None  # authorization_pending / slow_down: keep polling
        hint = str(payload.get("error_description", "") or error or f"HTTP {response.status_code}")
        raise McpError(f"Сервер авторизации отказал: {hint[:200]}")
    return payload


def _default_prompt(main: str, note: str) -> None:
    print(main, flush=True)
    print(note, flush=True)


Callable2 = Any  # the seam type alias (kept simple: callables with whatever signature)
