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
    # Deferred behind the tool-search bridge: registered, searchable, hidden
    # from the request until a search unlocks it.
    assert "mcp_fixture_echo" not in loop._enabled
    assert "tool_search" in loop._enabled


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


# ------------------------------------------------------------- lazy connect

from reeve.mcp.tools import build_mcp_tools  # noqa: E402


def test_lazy_second_assembly_does_not_spawn(tmp_path):
    """First assembly is eager and writes the snapshot; the next assembly
    registers tools from the snapshot without spawning the server — the
    client process starts only on the first actual call."""
    import json as _json

    from reeve.mcp.cache import McpSchemaCache, config_fingerprint
    from reeve.mcp.client import close_all_clients, get_client

    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    cache_path = tmp_path / "mcp-schema-cache.json"

    first = build_mcp_tools(
        "lazy", command=sys.executable, args=[str(script)],
        confirm=True, cwd=tmp_path, cache_path=cache_path, lazy=True,
    )
    assert [t.name for t in first] == ["mcp_lazy_echo", "mcp_lazy_boom"]
    snapshot = _json.loads(cache_path.read_text(encoding="utf-8"))
    assert snapshot["servers"]["lazy"]["fingerprint"] == config_fingerprint(sys.executable, [str(script)], tmp_path)

    close_all_clients()  # kill the eager child; the next build must not spawn
    second = build_mcp_tools(
        "lazy", command=sys.executable, args=[str(script)],
        confirm=True, cwd=tmp_path, cache_path=cache_path, lazy=True,
    )
    assert [t.name for t in second] == ["mcp_lazy_echo", "mcp_lazy_boom"]
    client = get_client("lazy", sys.executable, [str(script)], tmp_path)
    assert client.alive is False  # registered from the snapshot, no spawn
    # The first actual call spawns the server on demand and answers.
    assert second[0].run({"text": "лениво"}, tmp_path) == "эхо: лениво"
    assert client.alive is True
    client.close()


def test_stale_fingerprint_falls_back_eager(tmp_path):
    """A snapshot with a wrong fingerprint is ignored: eager connect runs
    and rewrites the snapshot with the current one."""
    import json as _json

    from reeve.mcp.client import get_client

    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(
        _json.dumps({"version": 1, "servers": {"stale": {"fingerprint": "устаревший", "tools": []}}}),
        encoding="utf-8",
    )
    tools = build_mcp_tools(
        "stale", command=sys.executable, args=[str(script)],
        confirm=False, cwd=tmp_path, cache_path=cache_path, lazy=True,
    )
    assert [t.name for t in tools] == ["mcp_stale_echo", "mcp_stale_boom"]
    assert get_client("stale", sys.executable, [str(script)], tmp_path).alive  # eager: spawned
    snapshot = _json.loads(cache_path.read_text(encoding="utf-8"))
    assert snapshot["servers"]["stale"]["fingerprint"] != "устаревший"
    get_client("stale", sys.executable, [str(script)], tmp_path).close()


def test_snapshot_refresh_write_through_on_first_call(tmp_path):
    """A stale-but-fingerprint-fresh snapshot (phantom tool) is replaced
    by the live tools/list on the first successful call."""
    import json as _json

    from reeve.mcp.cache import config_fingerprint

    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    cache_path = tmp_path / "cache.json"
    fp = config_fingerprint(sys.executable, [str(script)], tmp_path)
    cache_path.write_text(
        _json.dumps({"version": 1, "servers": {
            "phantom": {"fingerprint": fp, "tools": [
                {"name": "phantom", "description": "призрак",
                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
            ]}}}),
        encoding="utf-8",
    )
    tools = build_mcp_tools(
        "phantom", command=sys.executable, args=[str(script)],
        confirm=False, cwd=tmp_path, cache_path=cache_path, lazy=True,
    )
    assert [t.name for t in tools] == ["mcp_phantom_phantom"]  # built from the stale snapshot
    result = tools[0].run({"text": "первый"}, tmp_path)  # spawns, answers, refreshes
    assert "эхо: первый" in result
    snapshot = _json.loads(cache_path.read_text(encoding="utf-8"))
    names = [item["name"] for item in snapshot["servers"]["phantom"]["tools"]]
    assert names == ["echo", "boom"]  # the live list replaced the phantom
