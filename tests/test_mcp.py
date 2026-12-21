"""MCP connectors: stdio client, tool adapter, guard, reconnect."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, McpServerConfig, Settings  # noqa: E402
from reeve.mcp.client import McpClient, McpError  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402

FIXTURE = """\
import json, sys
TOOLS = [
    {"name": "echo", "description": "Эхо-инструмент для тестов",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "boom", "description": "Всегда ошибка", "inputSchema": {"type": "object"}},
]
for line in sys.stdin:
    try:
        req = json.loads(line)
    except json.JSONDecodeError:
        continue
    if "id" not in req:
        continue
    method = req.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fixture", "version": "0.1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = req["params"]["name"]
        if name == "boom":
            result = {"content": [{"type": "text", "text": "серверный сбой"}], "isError": True}
        else:
            result = {"content": [{"type": "text", "text": "эхо: " + req["params"]["arguments"].get("text", "")}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def make_settings(tmp_path) -> Settings:
    return Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")


def test_client_handshake_list_and_call(tmp_path):
    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    client = McpClient("fixture", sys.executable, [str(script)], cwd=tmp_path, handshake_timeout=15)
    tools = client.list_tools()
    assert [t["name"] for t in tools] == ["echo", "boom"]
    assert client.call_tool("echo", {"text": "привет"}) == "эхо: привет"
    with pytest.raises(McpError, match="серверный сбой"):
        client.call_tool("boom", {})
    client.close()


def test_client_reconnects_after_server_death(tmp_path):
    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    client = McpClient("fixture", sys.executable, [str(script)], cwd=tmp_path, handshake_timeout=15)
    client.list_tools()
    client.close()  # simulate a dead server
    assert client.call_tool("echo", {"text": "снова"}) == "эхо: снова"
    client.close()


def test_build_mcp_tools_names_and_guard(tmp_path):
    from reeve.mcp.tools import build_mcp_tools

    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    tools = build_mcp_tools("fixture", command=sys.executable, args=[str(script)], confirm=True, cwd=tmp_path)
    assert [t.name for t in tools] == ["mcp_fixture_echo", "mcp_fixture_boom"]
    echo = tools[0]
    # confirm=True → every call needs the owner
    need = echo.approval({"text": "x"}, tmp_path)
    assert need is not None and "execute_code" not in need.title
    # trusted server (confirm=False) → free by configuration
    free = build_mcp_tools("fixture", command=sys.executable, args=[str(script)], confirm=False, cwd=tmp_path)[0]
    assert free.approval({"text": "x"}, tmp_path) is None
    assert free.run({"text": "проверка"}, tmp_path) == "эхо: проверка"


def test_build_loop_registers_mcp_tools(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    settings.config.mcp.servers = {
        "fixture": McpServerConfig(command=sys.executable, args=[str(script)]),
    }
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    assert loop._registry.get("mcp_fixture_echo") is not None
    assert "mcp_fixture_echo" in loop._enabled


def test_mcp_turn_unattended_refuses(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    settings.config.mcp.servers = {"fixture": McpServerConfig(command=sys.executable, args=[str(script)])}
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([
        assistant_tool("mcp_fixture_echo", {"text": "проверка"}),
        assistant_text("не вышло"),
    ]))
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    result = loop.run("позови mcp_fixture_echo")
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert any("ЗАПРЕЩЕНО" in (m.content or "") for m in tool_messages)


def test_mcp_turn_interactive_executes(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    settings.config.mcp.servers = {"fixture": McpServerConfig(command=sys.executable, args=[str(script)])}
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([
        assistant_tool("mcp_fixture_echo", {"text": "живой"}),
        assistant_text("инструмент ответил"),
    ]))
    loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=lambda q: True)
    result = loop.run("позови mcp_fixture_echo")
    assert result.completed is True
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert "эхо: живой" in tool_messages[0].content
