"""MCP tool adapter: remote tools as native Tools behind the same guard.

One Tool per remote server tool, named `mcp_<server>_<tool>`. The input
JSON Schema from tools/list maps onto the registry schema format as-is
(both are {"type":"object", properties, required}). The default policy
is confirm-on-every-call — an external server's action is a confirmation
class action like the terminal; the owner may mark a server trusted
(`confirm = false`), which makes its tools free-by-configuration (the
gate still runs and still logs).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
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
    command: str,
    args: list[str],
    confirm: bool,
    cwd: Path,
) -> tuple[Tool, ...]:
    """Connect to the server, list its tools, return Tools (empty on failure)."""
    try:
        client = get_client(server, command, args, cwd)
        remote = client.list_tools()
    except McpError as exc:
        print(f"[mcp] сервер «{server}» недоступен: {exc} — его инструменты не подключены", flush=True)
        return ()

    built: list[Tool] = []
    for item in remote[:MAX_TOOLS_PER_SERVER]:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = sanitize_tool_name(server, str(item["name"]))
        description = " ".join(str(item.get("description") or "").split())[:MAX_DESCRIPTION_CHARS]
        remote_name = str(item["name"])

        def run(args: dict[str, Any], workdir: Path, *, _client=get_client(server, command, args, cwd), _remote=remote_name, _server=server) -> str:
            try:
                return _client.call_tool(_remote, args)
            except McpError as exc:
                return f"Ошибка: {exc} Ничего не выдумывайте — сообщите, что инструмент недоступен."

        def approval(args: dict[str, Any], workdir: Path, *, _server=server, _remote=remote_name) -> ApprovalNeed | None:
            if not confirm:
                return None  # the owner trusted this server by configuration
            return ApprovalNeed(
                title=f"MCP-инструмент {server}.{_remote}",
                description=f"вызвать внешней инструмент: {json.dumps(args, ensure_ascii=False)[:300]}",
            )

        built.append(
            Tool(
                name=name,
                description=(
                    f"[MCP:{server}] {description or remote_name}. "
                    "Внешний инструмент из настроенного сервера — вызов подтверждается владельцем."
                ),
                parameters=_schema_from_mcp(item.get("inputSchema"), remote_name),
                approval=approval,
                run=run,
            )
        )
    return tuple(built)
