"""ACP completion: session list, load (history replay), set_model."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.acp import AcpAgent  # noqa: E402
from reeve.config import Settings  # noqa: E402


def make_settings(tmp_path) -> Settings:
    from reeve.config import Config, Settings

    return Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def make_agent(tmp_path, monkeypatch, script):
    providers = iter([FakeProvider(script)])
    updates: list[dict] = []
    agent = AcpAgent(make_settings(tmp_path), send=updates.append)
    if monkeypatch is not None:
        monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))
    return agent, updates


def test_sessions_list(tmp_path):
    """session/list returns recent sessions from storage."""
    from reeve.storage import Storage

    settings = make_settings(tmp_path)
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.rename_session(sid, "Моя сессия")
    storage.close()

    agent, _updates = make_agent(tmp_path, None, [])
    agent._settings = settings
    result = agent._sessions_list({}, {})
    assert "sessions" in result
    assert any(s["sessionId"] == sid for s in result["sessions"])


def test_session_load_replays_history(tmp_path, monkeypatch):
    """session/load streams the prior transcript as session/update rows
    BEFORE the response, then the session is live for further prompts."""
    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage

    settings = make_settings(tmp_path)
    agent, updates = make_agent(tmp_path, monkeypatch, [assistant_text("продолжаю")])
    # Seed a dialog: system + user + assistant.
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="Ты — Рив."))
    storage.add_message(sid, ChatMessage(role="user", content="первый вопрос"))
    storage.add_message(sid, ChatMessage(role="assistant", content="первый ответ"))
    storage.close()

    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/load",
        "params": {"sessionId": sid, "cwd": str(tmp_path)},
    })
    assert response["result"]["sessionId"] == sid, response
    # The history streamed BEFORE the response: user + assistant chunks.
    chunk_updates = [u for u in updates if u.get("method") == "session/update"]
    kinds = [u["params"]["update"]["sessionUpdate"] for u in chunk_updates]
    assert "user_message_chunk" in kinds and "agent_message_chunk" in kinds
    # The session is registered for further prompts.
    assert sid in agent._sessions


def test_session_load_unknown_refuses(tmp_path):
    settings = make_settings(tmp_path)
    agent, _updates = make_agent(tmp_path, None, [])
    response = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/load",
        "params": {"sessionId": "ghost", "cwd": str(tmp_path)},
    })
    assert "error" in response.get("result", response)


def test_session_set_model(tmp_path):
    settings = make_settings(tmp_path)
    agent, updates = make_agent(tmp_path, None, [assistant_text("готово")])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    session_id = created["result"]["sessionId"]
    result = agent.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "session/set_model",
        "params": {"sessionId": session_id, "modelId": "other-model"},
    })
    assert result["result"] == {} or "error" not in result["result"]
    loop = agent._sessions[session_id]
    assert loop._provider.model == "other-model"
