"""MCP tool adapter: remote tools as native Tools behind the same guard.

One Tool per remote server tool, named `mcp_<server>_<tool>`. The input
JSON Schema from tools/list maps onto the registry schema format as-is
(both are {"type":"object", properties, required}). The default policy
is confirm-on-every-call — an external server's action is a confirmation
class action like the terminal; the owner may mark a server trusted
(`confirm = false`), which makes its tools free-by-configuration (the
gate still runs and still logs).

Lazy connect (default): when a fresh schema snapshot exists for this
launch config, the Tools are built from the snapshot WITHOUT spawning
the server; the first actual call spawns it (the client respawns
honestly on death) and refreshes the snapshot once. A missing or stale
snapshot falls back to the eager connect of previous builds.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from reeve.approval import ApprovalNeed
from reeve.mcp.cache import McpSchemaCache, config_fingerprint
from reeve.mcp.client import McpError, get_client
from reeve.tools.registry import Tool, json_object_schema

_SANITIZE = re.compile(r"[^a-z0-9]+")
MAX_TOOLS_PER_SERVER = 40
MAX_DESCRIPTION_CHARS = 300


def sanitize_tool_name(server: str, tool: str) -> str:
    server_part = _SANITIZE.sub("_", server.strip().lower()).strip("_") or "server"
    tool_part = _SANITIZE.sub("_", tool.strip().lower()).strip("_") or "tool"
    return f"mcp_{server_part}_{tool_part}"[:64]


def _schema_from_mcp(input_schema: Any, fallback_name: str) -> dict[str, Any]:
    """tools/list inputSchema → registry object schema (pass-through when valid)."""
    if isinstance(input_schema, dict) and input_schema.get("type") == "object":
        properties = input_schema.get("properties")
        if isinstance(properties, dict):
            schema = {
                "type": "object",
                "properties": {
                    key: value if isinstance(value, dict) else {"type": "string"}
                    for key, value in properties.items()
                },
            }
            required = input_schema.get("required")
            if isinstance(required, list) and required:
                schema["required"] = [str(item) for item in required]
            return schema
    return {
        "type": "object",
        "properties": {
            "input": {"type": "string", "description": "Аргументы инструмента (JSON-строка, если структура сложная)"},
        },
        "required": [],
    }


def build_mcp_tools(
    server: str,
    *,
    command: str = "",
    args: list[str] | None = None,
    confirm: bool,
    cwd: Path,
    cache_path: Path | None = None,
    lazy: bool = True,
    url: str = "",
    headers: dict[str, str] | None = None,
    oauth_client_id: str = "",
    oauth_scope: str = "",
    elicit: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[Tool, ...]:
    """Build Tools from the server's tool list (empty on failure).

    `url` selects the HTTP transport (no child process, static headers);
    otherwise the stdio transport spawns `command`. With `lazy` and a
    fresh snapshot the server is NOT spawned at assembly — the first
    actual call spawns it and refreshes the snapshot once. Without a
    snapshot the eager connect runs and writes the snapshot
    write-through for the next assembly.
    """
    args = list(args or [])
    is_http = bool(url) and not command
    if bool(url) and bool(command):
        print(f"[mcp] сервер «{server}»: заданы и url, и command — использую HTTP ({url})", flush=True)
    if not is_http and not command:
        print(f"[mcp] сервер «{server}»: не заданы ни command, ни url — пропущен", flush=True)
        return ()

    fingerprint = config_fingerprint(command, args, cwd, url=url)
    cache = McpSchemaCache(cache_path) if cache_path is not None else None
    remote: list[dict[str, Any]] | None = None
    from_snapshot = False
    if lazy and cache is not None:
        remote = cache.get(server, fingerprint)
        from_snapshot = remote is not None
    client = _make_client(
        server, command, args, cwd, url, headers,
        cache_path=cache_path, oauth_client_id=oauth_client_id, oauth_scope=oauth_scope,
    )
    if elicit is not None and client is not None and not is_http:
        client.elicitation = elicit
    if remote is None:
        try:
            remote = client.list_tools()
        except McpError as exc:
            print(f"[mcp] сервер «{server}» недоступен: {exc} — его инструменты не подключены", flush=True)
            return ()
        if cache is not None:
            cache.put(server, fingerprint, remote)  # write-through for the next lazy assembly

    built: list[Tool] = []
    for item in remote[:MAX_TOOLS_PER_SERVER]:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = sanitize_tool_name(server, str(item["name"]))
        description = " ".join(str(item.get("description") or "").split())[:MAX_DESCRIPTION_CHARS]
        remote_name = str(item["name"])
        refreshed = [not from_snapshot]  # the first call of a snapshot tool refreshes once

        def run(args: dict[str, Any], workdir: Path, *, _client=client, _remote=remote_name, _server=server, _refreshed=refreshed, _cache=cache, _fp=fingerprint) -> str:
            try:
                result = _client.call_tool(_remote, args)
            except McpError as exc:
                return f"Ошибка: {exc} Ничего не выдумывайте — сообщите, что инструмент недоступен."
            if not _refreshed[0] and _client.alive and _cache is not None:
                # Best-effort write-through: the live tools/list replaces a
                # possibly stale snapshot (phantom tools then fail honestly).
                _refreshed[0] = True
                try:
                    _cache.put(_server, _fp, _client.list_tools(force=True))
                except McpError:
                    pass  # the call already succeeded — the cache can wait
            return result

        def approval(args: dict[str, Any], workdir: Path, *, _server=server, _remote=remote_name) -> ApprovalNeed | None:
            if not confirm:
                return None  # the owner trusted this server by configuration
            return ApprovalNeed(
                title=f"MCP-инструмент {server}.{_remote}",
                description=f"вызвать внешней инструмент: {json.dumps(args, ensure_ascii=False)[:300]}",
            )

        transport_note = (
            " (удалённый, HTTP)" if is_http else " (ленивый запуск: сервер стартует при первом вызове)" if from_snapshot else ""
        )
        built.append(
            Tool(
                name=name,
                description=(
                    f"[MCP:{server}] {description or remote_name}. "
                    f"Внешний инструмент из настроенного сервера — вызов подтверждается владельцем.{transport_note}"
                ),
                parameters=_schema_from_mcp(item.get("inputSchema"), remote_name),
                approval=approval,
                run=run,
                closed_schema=False,  # a server's schema may list less than it accepts
            )
        )
    return tuple(built)


def _make_client(
    server: str,
    command: str,
    args: list[str],
    cwd: Path,
    url: str,
    headers: dict[str, str] | None,
    cache_path: Path | None = None,
    oauth_client_id: str = "",
    oauth_scope: str = "",
):
    """The transport client: HTTP for a url, stdio for a command. An
    OAuth server resolves its Bearer from the token store (expired →
    refreshed in place; absent → an honest `reeve mcp login` hint)."""
    if url and not command:
        from reeve.mcp.http_client import McpHttpClient

        effective_headers = dict(headers or {})
        if oauth_client_id:
            from reeve.mcp.oauth import TokenStore, ensure_bearer_token

            store = TokenStore(
                (cache_path.parent if cache_path else Path.cwd()) / f"mcp-token-{server}.json"
            )
            token = ensure_bearer_token(
                store,
                client_id=oauth_client_id,
                scope=oauth_scope,
                server_url=url,
            )
            effective_headers.setdefault("Authorization", f"Bearer {token}")
        return McpHttpClient(server, url, effective_headers)
    return get_client(server, command, args, cwd)
