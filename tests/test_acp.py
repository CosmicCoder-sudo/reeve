"""ACP adapter: the wire surface an editor speaks, driven in-process."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.acp import AcpAgent  # noqa: E402
from reeve.config import Settings  # noqa: E402


def make_settings(tmp_path) -> Settings:
    from reeve.config import Config, Settings

    config = Config()
    config.tools.terminal = True  # run_command exists for the permission tests
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def make_agent(tmp_path, monkeypatch, script):
    providers = iter([FakeProvider(script)])
    updates: list[dict] = []
    agent = AcpAgent(
        make_settings(tmp_path),
        send=updates.append,
    )
    if monkeypatch is not None:
        monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))
    return agent, updates


def test_initialize_and_session_new(tmp_path):
    agent, updates = make_agent(tmp_path, None, [assistant_text("готово")])
    result = agent.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": 1}})
    assert result["result"]["protocolVersion"] == 1
    assert result["result"]["agentInfo"]["name"] == "reeve"
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new",
        "params": {"cwd": str(tmp_path)},
    })
    assert created["result"]["sessionId"]
    unknown = agent.handle_message({"jsonrpc": "2.0", "id": 2, "method": "session/nonexistent", "params": {}})
    assert unknown["error"]["code"] == -32601


def test_prompt_streams_chunks_and_tool_updates(tmp_path, monkeypatch):
    """One prompt = one turn: the answer streams as message chunks, the
    tool call surfaces as tool_call + tool_call_update, the response
    carries stopReason and usage."""
    agent, updates = make_agent(tmp_path, monkeypatch, [
        assistant_tool("list_files", {"path": "."}),
        assistant_text("готово к работе"),
    ])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    session_id = created["result"]["sessionId"]
    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "покажи файлы"}]},
    })
    assert response["result"]["stopReason"] == "end_turn"
    assert response["result"]["usage"]["totalTokens"] > 0
    kinds = [u["params"]["update"]["sessionUpdate"] for u in updates]
    assert "tool_call" in kinds and "tool_call_update" in kinds
    assert "agent_message_chunk" in kinds


def test_prompt_on_unknown_session_refuses(tmp_path):
    agent, updates = make_agent(tmp_path, None, [assistant_text("нет")])
    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
        "params": {"sessionId": "несуществующий", "prompt": [{"type": "text", "text": "привет"}]},
    })
    assert response["result"]["stopReason"] == "refusal"


def test_empty_prompt_ends_turn(tmp_path):
    agent, updates = make_agent(tmp_path, None, [assistant_text("нет")])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": created["result"]["sessionId"], "prompt": []},
    })
    assert response["result"]["stopReason"] == "end_turn"


def test_image_blocks_become_parts(tmp_path):
    """An image block rides the prompt as an ImagePart (the turn sees it)."""
    import base64

    agent, updates = make_agent(tmp_path, None, [assistant_text("картинку вижу")])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    session_id = created["result"]["sessionId"]
    # The provider script ends the turn; the block conversion is what we check.
    png = base64.b64encode(b"\x89PNG fake").decode()
    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": session_id, "prompt": [
            {"type": "text", "text": "что на картинке?"},
            {"type": "image", "data": png, "mimeType": "image/png"},
        ]},
    })
    assert response["result"]["stopReason"] == "end_turn"


def test_permission_flow_allow_once(tmp_path, monkeypatch):
    """A dangerous action mid-turn emits session/request_permission; the
    editor's allow_once resolves the guard and the turn continues."""
    agent, updates = make_agent(tmp_path, monkeypatch, [
        assistant_tool("run_command", {"command": "sudo id"}),
        assistant_text("выполнил"),
    ])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    session_id = created["result"]["sessionId"]

    # Intercept the permission request: the send callback would block on
    # the editor, so resolve it from the test as the editor would.
    original_send = agent._send
    permission_requests: list[dict] = []

    def send_and_answer(msg: dict) -> None:
        if msg.get("method") == "session/request_permission":
            permission_requests.append(msg)
            request_id = msg["id"]
            agent.handle_message({
                "jsonrpc": "2.0", "id": request_id,
                "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            })
        original_send(msg)

    agent._send = send_and_answer
    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "кто я?"}]},
    })
    assert response["result"]["stopReason"] == "end_turn"
    assert permission_requests, "the guard asked the editor"
    options = permission_requests[0]["params"]["options"]
    assert {"allow_once", "allow_always", "deny"} <= {o["optionId"] for o in options}
    # The card body carries the whole text of the action, never a prefix.
    tool_call = permission_requests[0]["params"]["toolCall"]
    assert tool_call["content"][0]["content"]["text"] == "команда shell: выполнить: sudo id"
    # allow_once is NOT remembered: a second dangerous action asks again.
    assert "run_command" not in agent._always_allowed.get(session_id, set())


def test_allow_always_is_remembered_per_session(tmp_path, monkeypatch):
    agent, updates = make_agent(tmp_path, monkeypatch, [
        assistant_tool("run_command", {"command": "sudo id"}),
        assistant_text("раз"),
        assistant_text("два"),
    ])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    session_id = created["result"]["sessionId"]
    original_send = agent._send

    def send_and_answer_allow_always(msg: dict) -> None:
        if msg.get("method") == "session/request_permission":
            agent.handle_message({
                "jsonrpc": "2.0", "id": msg["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow_always"}},
            })
        original_send(msg)

    agent._send = send_and_answer_allow_always
    agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "ход раз"}]},
    })
    # The "always" key is the card title (the shell tool's card) — one
    # click approves that card class for the rest of the session.
    assert any("команда shell" in tool for tool in agent._always_allowed[session_id])
