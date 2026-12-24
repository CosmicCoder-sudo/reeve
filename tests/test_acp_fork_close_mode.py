"""ACP batch 24: fork, close, set_mode (ask/refuse), native plan updates."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.acp import AcpAgent  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402


def make_settings(tmp_path) -> Settings:
    from reeve.config import Settings

    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    return Settings(
        config=config, config_path=None, env_path=None,
        api_key="k", base_url="https://x/v1", model="m",
    )


def make_agent(tmp_path, monkeypatch, script):
    providers = iter([FakeProvider(script), FakeProvider(script), FakeProvider(script)])
    updates: list[dict] = []
    agent = AcpAgent(make_settings(tmp_path), send=updates.append)
    if monkeypatch is not None:
        monkeypatch.setattr(
            runtime, "make_provider",
            lambda s, model=None: next(providers) if model is None else FakeProvider(script, model=model),
        )
    return agent, updates


def _new(agent):
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "."},
    })
    return created["result"]


def test_fork_copies_and_child_is_live(tmp_path, monkeypatch):
    """session/fork: the child gets its own id and a copied transcript;
    the child loop is registered for further prompts."""
    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage

    settings = make_settings(tmp_path)
    agent, _updates = make_agent(tmp_path, monkeypatch, [assistant_text("продолжаю")])
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir=".", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="Ты — Рив."))
    storage.add_message(sid, ChatMessage(role="user", content="вопрос родителя"))
    storage.add_message(sid, ChatMessage(role="assistant", content="ответ родителя"))
    storage.close()

    result = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/fork",
        "params": {"sessionId": sid, "cwd": str(tmp_path)},
    })
    child = result["result"]
    assert "error" not in child, result
    assert child["sessionId"] != sid
    assert child["currentModeId"] == "ask" and {m["id"] for m in child["modes"]} == {"ask", "refuse"}

    # The child row exists with the copied messages and the `fork` mode.
    storage = Storage(settings.resolve_storage_path())
    try:
        assert storage.session_exists(child["sessionId"])
        copied = storage.get_messages(child["sessionId"])
    finally:
        storage.close()
    assert [m.content for m in copied[1:]] == ["вопрос родителя", "ответ родителя"]

    # The child is live: it sits in the registry with a restored loop.
    assert child["sessionId"] in agent._sessions
    assert agent._sessions[child["sessionId"]].session_id == child["sessionId"]


def test_fork_unknown_session_refuses(tmp_path, monkeypatch):
    agent, _updates = make_agent(tmp_path, monkeypatch, [])
    result = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/fork",
        "params": {"sessionId": "ghost"},
    })
    assert "error" in result["result"]


def test_close_cancels_and_frees(tmp_path, monkeypatch):
    """session/close: the loop is dropped and the bookkeeping released;
    a later session/load can attach the same transcript again."""
    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage

    settings = make_settings(tmp_path)
    agent, _updates = make_agent(tmp_path, monkeypatch, [assistant_text("после возврата")])
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir=".", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="Ты — Рив."))
    storage.add_message(sid, ChatMessage(role="user", content="ранний вопрос"))
    storage.close()

    loaded = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/load",
        "params": {"sessionId": sid, "cwd": str(tmp_path)},
    })
    assert "sessionId" in loaded["result"]
    agent._always_allowed[sid] = {"команда shell"}
    agent._session_modes[sid] = "refuse"

    closed = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/close",
        "params": {"sessionId": sid},
    })
    assert closed["result"] == {}
    assert sid not in agent._sessions
    assert sid not in agent._always_allowed
    assert sid not in agent._session_modes

    # The transcript stays re-attachable.
    again = agent.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "session/load",
        "params": {"sessionId": sid, "cwd": str(tmp_path)},
    })
    assert again["result"]["sessionId"] == sid


def test_set_mode_switches_guard(tmp_path, monkeypatch):
    """set_mode swaps the gate policy in place; the gate never turns off."""
    from reeve.approval import Mode

    agent, _updates = make_agent(tmp_path, monkeypatch, [])
    sid = _new(agent)["sessionId"]
    loop = agent._sessions[sid]
    assert loop._gate.mode is Mode.INTERACTIVE

    ask = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/set_mode",
        "params": {"sessionId": sid, "modeId": "refuse"},
    })
    assert ask["result"] == {}
    assert loop._gate.mode is Mode.SCHEDULED
    assert agent._session_modes[sid] == "refuse"

    back = agent.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "session/set_mode",
        "params": {"sessionId": sid, "modeId": "ask"},
    })
    assert back["result"] == {}
    assert loop._gate.mode is Mode.INTERACTIVE

    bad = agent.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "session/set_mode",
        "params": {"sessionId": sid, "modeId": "off"},
    })
    assert bad["result"]["error"]["code"] == -32602
    assert loop._gate.mode is Mode.INTERACTIVE  # the guard never changed


def test_refuse_mode_refuses_without_card(tmp_path, monkeypatch):
    """In refuse mode a dangerous action is refused honestly: the model
    gets an explanation, no permission card is opened."""
    from fake_provider import assistant_tool

    script = [
        assistant_tool("run_command", {"command": "sudo rm -rf /"}, call_id="c1"),
        assistant_text("понял, обошёлся"),
    ]
    agent, updates = make_agent(tmp_path, monkeypatch, script)
    sid = _new(agent)["sessionId"]
    agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/set_mode",
        "params": {"sessionId": sid, "modeId": "refuse"},
    })

    result = agent.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
        "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "сделай опасное"}]},
    })
    assert result["result"]["stopReason"] == "end_turn"
    # No permission card went out for the dangerous call.
    cards = [u for u in updates if u.get("method") == "session/request_permission"]
    assert cards == []
    # The turn still finished with a final answer.
    assert result["result"]["stopReason"] == "end_turn"


def test_session_new_carries_modes(tmp_path, monkeypatch):
    agent, _updates = make_agent(tmp_path, monkeypatch, [])
    result = _new(agent)
    assert {m["id"] for m in result["modes"]} == {"ask", "refuse"}
    assert result["modes"][0] == {
        "id": "ask", "name": "Ask", "description": "Confirm dangerous actions in a dialog",
    }
    assert result["currentModeId"] == "ask"


def test_plan_update_on_todo_write(tmp_path, monkeypatch):
    """A successful todo_write emits a native plan update with mapped
    statuses (done → completed), before the tool_call notifications."""
    from fake_provider import assistant_tool

    items = [
        {"text": "первый шаг", "status": "done"},
        {"text": "второй шаг", "status": "in_progress"},
        {"text": "третий шаг", "status": "pending"},
    ]
    script = [
        assistant_tool("todo_write", {"items": items}, call_id="t1"),
        assistant_text("план записан"),
    ]
    agent, updates = make_agent(tmp_path, monkeypatch, script)
    sid = _new(agent)["sessionId"]
    result = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "составь план"}]},
    })
    assert result["result"]["stopReason"] == "end_turn"
    plans = [u for u in updates
             if u.get("method") == "session/update"
             and u["params"]["update"].get("sessionUpdate") == "plan"]
    assert len(plans) == 1
    entries = plans[0]["params"]["update"]["entries"]
    assert [e["content"] for e in entries] == ["первый шаг", "второй шаг", "третий шаг"]
    assert [e["status"] for e in entries] == ["completed", "in_progress", "pending"]
    assert all(e["priority"] == "medium" for e in entries)
