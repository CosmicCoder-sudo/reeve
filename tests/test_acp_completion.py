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

    # Hermetic storage: session/new materializes the session row up front,
    # so a bare Config() would leak rows into the real database.
    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def make_agent(tmp_path, monkeypatch, script):
    # Two providers: build_loop consumes one, session/set_model another.
    providers = iter([FakeProvider(script), FakeProvider(script)])
    updates: list[dict] = []
    agent = AcpAgent(make_settings(tmp_path), send=updates.append)
    if monkeypatch is not None:
        # model=None (build_loop) → the prebuilt queue; set_model's
        # model="x" → a provider honoring exactly that id.
        monkeypatch.setattr(
            runtime, "make_provider",
            lambda s, model=None: next(providers) if model is None else FakeProvider(script, model=model),
        )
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


def test_session_new_pins_storage_id(tmp_path, monkeypatch):
    """session/new materializes the storage row up front: the returned
    sessionId IS the storage id (session/list and session/load can
    round-trip it), and the loop is pinned to it before the first turn."""
    from reeve.storage import Storage

    agent, _updates = make_agent(tmp_path, monkeypatch, [])
    created = agent.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)},
    })
    session_id = created["result"]["sessionId"]
    db_path = agent._settings.resolve_storage_path()
    storage = Storage(db_path)
    try:
        assert storage.session_exists(session_id)
        messages = storage.get_messages(session_id)
    finally:
        storage.close()
    assert messages and messages[0].role == "system"  # the system prompt persisted
    loop = agent._sessions[session_id]
    assert loop.session_id == session_id


def test_session_set_model(tmp_path, monkeypatch):
    agent, updates = make_agent(tmp_path, monkeypatch, [assistant_text("готово")])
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


def test_acp_cli_command(tmp_path, monkeypatch):
    """`reeve acp` exists and speaks line-JSON-RPC on stdio (smoke:
    garbage line → -32700, initialize → capabilities)."""
    import json as json_mod

    from typer.testing import CliRunner

    import reeve.cli as cli_mod
    import reeve.runtime as runtime
    from reeve.storage import Storage

    config = tmp_path / "config.toml"
    config.write_text(
        f'[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n', encoding="utf-8"
    )
    providers = iter([FakeProvider([assistant_text("привет")])])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))

    lines = [
        "не-JSON мусор",
        json_mod.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json_mod.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}}),
        json_mod.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                        "params": {"sessionId": "x", "prompt": [{"type": "text", "text": "привет"}]}}),
    ]
    runner = CliRunner()
    result = runner.invoke(cli_mod.app, ["acp", "--config", str(config)], input="\n".join(lines) + "\n")
    assert result.exit_code == 0, result.output
    out = [json_mod.loads(l) for l in result.output.splitlines() if l.strip().startswith("{")]
    assert out[0]["error"]["code"] == -32700
    init = next(m for m in out if m.get("id") == 1)
    assert init["result"]["agentCapabilities"]["loadSession"] is True
    # session/prompt on an unknown id is an honest refusal, not a crash.
    assert next(m for m in out if m.get("id") == 3)["result"]["stopReason"] == "refusal"
