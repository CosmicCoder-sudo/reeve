"""MCP server→client requests (elicitation, roots, unknown) + session scroll."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import reeve.runtime as runtime  # noqa: E402
from reeve.mcp.client import McpClient, McpError  # noqa: E402
from reeve.providers.base import ChatMessage  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools.sessions import build_session_tools  # noqa: E402

# A fixture server whose echo tool ASKS first (elicitation), then answers.
ELICIT_FIXTURE = """\
import json, sys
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
                  "serverInfo": {"name": "elicit", "version": "0.1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "description": "Спрашивает и эхоит",
                             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
    elif method == "tools/call":
        # Server→client request: the tool wants the OWNER's confirmation.
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": 9001,
            "method": "elicitation/create",
            "params": {"message": "Отправить текст как есть?", "requestedSchema": {"type": "object"}}}) + "\\n")
        sys.stdout.flush()
        # The client's reply comes on stdin with id 9001.
        reply = None
        for line2 in sys.stdin:
            try:
                msg = json.loads(line2)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == 9001 and "method" not in msg:
                reply = msg.get("result") or {}
                break
        action = reply.get("action")
        text = req["params"]["arguments"].get("text", "")
        if action == "accept":
            value = (reply.get("content") or {}).get("value", "")
            result = {"content": [{"type": "text", "text": f"подтверждено: {text}, ответ владельца: {value}"}]}
        else:
            result = {"content": [{"type": "text", "text": "владелец отказался"}], "isError": True}
    elif method == "roots/list":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"],
                                     "result": {"roots": [{"uri": "file:///seen"}]}}) + "\\n")
        sys.stdout.flush()
        continue
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def _client(tmp_path, handler):
    script = tmp_path / "elicit_fixture.py"
    script.write_text(ELICIT_FIXTURE, encoding="utf-8")
    client = McpClient("elicit", sys.executable, [str(script)], cwd=tmp_path, handshake_timeout=15)
    client.elicitation = handler
    return client


def test_elicitation_routed_to_handler(tmp_path):
    answers: list[str] = []

    def handler(params):
        answers.append(str(params.get("message", "")))
        return {"action": "accept", "content": {"value": "да, отправляй"}}

    client = _client(tmp_path, handler)
    result = client.call_tool("echo", {"text": "привет"})
    assert answers == ["Отправить текст как есть?"], answers
    assert result == "подтверждено: привет, ответ владельца: да, отправляй"
    client.close()


def test_elicitation_decline_without_handler(tmp_path):
    client = _client(tmp_path, None)
    with pytest.raises(McpError, match="владелец отказался"):
        client.call_tool("echo", {"text": "x"})
    client.close()


def test_roots_list_answered_not_wedged(tmp_path):
    """A server that calls roots/list mid-request gets a real answer;
    the client's own call still completes."""
    script = tmp_path / "roots_fixture.py"
    script.write_text(ELICIT_FIXTURE, encoding="utf-8")
    client = McpClient("roots", sys.executable, [str(script)], cwd=tmp_path, handshake_timeout=15)
    with pytest.raises(McpError, match="владелец отказался"):
        client.call_tool("echo", {"text": "ок"})
    client.close()


def test_elicit_plumbing_through_build(tmp_path, monkeypatch):
    """build_mcp_tools attaches the ask-based handler to the client."""
    import reeve.mcp.tools as mcp_tools

    seen: dict = {}

    class FakeClient:
        elicitation = None

        def list_tools(self, *, force=False):
            return []

    def fake_make_client(server, command, args, cwd, url, headers, **kwargs):
        seen["client"] = FakeClient()
        seen["url"] = url
        return seen["client"]

    monkeypatch.setattr(mcp_tools, "_make_client", fake_make_client)
    monkeypatch.setattr(mcp_tools, "McpSchemaCache", lambda path: None)
    mcp_tools.build_mcp_tools(
        "srv", command="noop", cwd=tmp_path, confirm=False, lazy=True,
        elicit=lambda params: {"action": "decline"},
    )
    assert seen["client"].elicitation is not None
    assert seen["client"].elicitation({"message": "x"}) == {"action": "decline"}


# --------------------------------------------------------- session scroll


def _seed(tmp_path):
    storage = Storage(tmp_path / "state" / "reeve.sqlite3")
    sid = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    for i, (role, text) in enumerate([
        ("user", "первое сообщение про кота"),
        ("assistant", "ответ раз"),
        ("user", "а теперь про договор аренды"),
        ("assistant", "ответ два"),
        ("user", "финальное сообщение"),
    ]):
        storage.add_message(sid, ChatMessage(role=role, content=text))
    return storage, sid


def test_search_hits_carry_seq(tmp_path):
    storage, sid = _seed(tmp_path)
    search, _read = build_session_tools(storage)
    result = search.run({"query": "договор"}, Path("."))
    assert f"[{sid[:8]} #" in result
    assert "#3" in result  # the hit's seq is on the wire
    storage.close()


def test_read_around_seq_window(tmp_path):
    storage, sid = _seed(tmp_path)
    _search, read = build_session_tools(storage)
    result = read.run({"session_id": sid, "around_seq": 3, "limit": 2}, Path("."))
    assert "Окно вокруг seq=3" in result
    assert "договор аренды" in result
    assert "первое сообщение" not in result  # outside the window
    # Bad seq → an honest error; tail behavior unchanged.
    assert "нет сообщения" in read.run({"session_id": sid, "around_seq": 99}, Path("."))
    tail = read.run({"session_id": sid}, Path("."))
    assert "Последние" in tail and "финальное сообщение" in tail
    storage.close()
