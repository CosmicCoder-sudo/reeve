"""Tool-search bridge: deferrable tools hide behind one searchable tool.

The unlocked tool must be callable in the same turn, with its real
schema in the request and its own guard class intact.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, McpServerConfig, Settings  # noqa: E402
from reeve.core.tool_search import classify_tools, should_activate  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402

FIXTURE = """\
import json, sys
TOOLS = [
    {"name": "echo", "description": "Эхо-инструмент для тестов: повторяет текст",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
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
        result = {"content": [{"type": "text", "text": "эхо: " + req["params"]["arguments"].get("text", "")}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def make_settings(tmp_path) -> Settings:
    return Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")


def mcp_settings(tmp_path) -> Settings:
    settings = make_settings(tmp_path)
    script = tmp_path / "mcp_fixture.py"
    script.write_text(FIXTURE, encoding="utf-8")
    settings.config.mcp.servers = {
        "fixture": McpServerConfig(command=sys.executable, args=[str(script)], confirm=False, lazy=True),
    }
    return settings


def test_classify_defers_mcp_and_configured_names():
    enabled = ["read_file", "write_file", "mcp_fix_echo", "session_search", "memory_read"]
    visible, deferred = classify_tools(None, enabled, ["session_search", "memory_read", "unknown_tool"])
    assert visible == ["read_file", "write_file"]
    assert deferred == ["mcp_fix_echo", "session_search", "memory_read"]  # unknown defer name ignored


def test_core_tool_ignores_defer_and_off_disables():
    enabled = ["read_file", "web_fetch"]
    visible, deferred = classify_tools(None, enabled, ["read_file", "web_fetch"])
    assert "read_file" in visible  # core never defers
    assert deferred == ["web_fetch"]
    assert should_activate("off", ["x"]) is False
    assert should_activate("auto", []) is False
    assert should_activate("auto", ["x"]) is True


def test_bridge_activates_and_hides_mcp(tmp_path):
    settings = mcp_settings(tmp_path)
    monkey_loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=lambda q: True)
    assert "tool_search" in monkey_loop._enabled
    assert "mcp_fixture_echo" not in monkey_loop._enabled  # hidden behind the bridge
    schemas = monkey_loop._registry.wire_schemas(monkey_loop._enabled)
    names = {item["function"]["name"] for item in schemas}
    assert "tool_search" in names and "mcp_fixture_echo" not in names


def test_search_unlocks_tool_within_the_turn(tmp_path):
    settings = mcp_settings(tmp_path)
    loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=lambda q: True)
    loop._provider = FakeProvider([
        assistant_tool("tool_search", {"queries": ["эхо повторяет текст"]}),
        assistant_tool("mcp_fixture_echo", {"text": "через мост"}),
        assistant_text("готово"),
    ])
    result = loop.run("найди инструмент эха и позови его")
    assert result.completed is True
    assert "mcp_fixture_echo" in loop._enabled  # unlocked mid-turn
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert any("эхо: через мост" in (m.content or "") for m in tool_messages)
    search_result = json.loads(tool_messages[0].content)
    match = search_result["results"][0]["matches"][0]
    assert match["name"] == "mcp_fixture_echo"
    assert match["required"] == ["text"]  # the full schema travels with the match


def test_unlocked_tool_still_passes_the_guard(tmp_path, monkeypatch):
    """Unattended mode: an unlocked external tool is still refused by the
    gate — the bridge only changes visibility, never the guard."""
    settings = mcp_settings(tmp_path)
    settings.config.mcp.servers["fixture"].confirm = True
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([
        assistant_tool("tool_search", {"queries": ["эхо"]}),
        assistant_tool("mcp_fixture_echo", {"text": "без спроса"}),
        assistant_text("конец"),
    ]))
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    result = loop.run("найди и позови эхо")
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert any("ЗАПРЕЩЕНО" in (m.content or "") for m in tool_messages)


def test_empty_search_ledger_hints_then_refuses(tmp_path):
    settings = mcp_settings(tmp_path)
    loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=lambda q: True)
    bridge = loop._registry.get("tool_search")
    for _ in range(2):
        out = bridge.run({"queries": ["жптклол"]}, tmp_path)
        assert "note" not in json.loads(out)
    third = json.loads(bridge.run({"queries": ["жптклол"]}, tmp_path))
    assert "не переформулируйте" in third["note"]
    for _ in range(2):  # calls 4 and 5: hint repeats
        bridge.run({"queries": ["жптклол"]}, tmp_path)
    sixth = bridge.run({"queries": ["жптклол"]}, tmp_path)
    assert sixth.startswith("Ошибка")  # honest refusal after 6 empty searches
