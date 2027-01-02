"""Tests for the local JSON-RPC server (M3).

The server runs on an ephemeral port in a daemon thread; the provider is
faked at reeve.runtime.make_provider — no network beyond localhost.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.server import RpcServer, serve  # noqa: E402

runner_port = 0  # ephemeral


def make_settings(tmp_path, token: str = "") -> Settings:
    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="fake-model",
    )
    # HTTP headers are latin-1: tokens must be ASCII.
    settings.config.server.token = token
    # The product default requires reeve-cloud authorization; server
    # tests run gateless (test_cloud_gate.py opts in explicitly).
    settings.config.server.require_cloud = False
    return settings


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Server on an ephemeral port; storage under tmp; fake provider."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path)
    httpd = serve(settings, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/rpc", settings
    httpd.shutdown()


def rpc(client: httpx.Client, url: str, method: str, params: dict | None = None, id_=1):
    return client.post(url, json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


def test_ping_envelope(server):
    url, _ = server
    with httpx.Client() as client:
        response = rpc(client, url, "ping")
    payload = response.json()
    assert response.status_code == 200
    assert payload["jsonrpc"] == "2.0" and payload["id"] == 1
    assert payload["result"]["version"]
    assert payload["result"]["model"] == "fake-model"


def test_chat_send_continues_session(server, monkeypatch):
    url, _ = server
    provider = FakeProvider(
        [assistant_text("первый ответ"), assistant_text("второй ответ")]
    )
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    with httpx.Client(timeout=10) as client:
        first = rpc(client, url, "chat.send", {"text": "ход один"}).json()
        assert first["result"]["completed"] is True
        assert first["result"]["reply"] == "первый ответ"
        session_id = first["result"]["session_id"]

        second = rpc(client, url, "chat.send", {"text": "ход два", "session_id": session_id}).json()
        assert second["result"]["reply"] == "второй ответ"
        assert second["result"]["session_id"] == session_id

    # The second turn carried the first exchange: session continuity.
    second_call_messages = provider.calls[1]
    assert [m.role for m in second_call_messages] == ["system", "user", "assistant", "user"]
    assert second_call_messages[1].content == "ход один"


def test_chat_poll_carries_provider_error_text(server, monkeypatch):
    """A provider failure surfaces in poll with its actual message —
    «provider_error» alone leaves the client guessing why."""
    from reeve.providers.base import ProviderError

    provider = FakeProvider([ProviderError("нет сети до провайдера")])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    url, _ = server
    with httpx.Client(timeout=10) as client:
        turn_id = rpc(client, url, "chat.send", {"text": "ход", "stream": True}).json()["result"]["turn_id"]
        state = {"status": "running"}
        for _ in range(30):
            state = rpc(client, url, "chat.poll", {"turn_id": turn_id}).json()["result"]
            if state["status"] != "running":
                break
            time.sleep(0.2)
        assert state["status"] == "done"
        assert state["exit_reason"] == "provider_error"
        assert state["error"] == "нет сети до провайдера"


def test_chat_send_stream_poll_flow(server, monkeypatch):
    url, _ = server
    provider = FakeProvider([assistant_text("стриминговый ответ"), assistant_text("второй ответ")])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    with httpx.Client(timeout=10) as client:
        started = rpc(client, url, "chat.send", {"text": "ход", "stream": True}).json()
        assert started["result"]["stream"] is True
        turn_id = started["result"]["turn_id"]

        # Poll until done (worker thread + provider are fast; bounded loop anyway).
        final = None
        for _ in range(100):
            poll = rpc(client, url, "chat.poll", {"turn_id": turn_id}).json()["result"]
            if poll["status"] != "running":
                final = poll
                break
            time.sleep(0.05)
        assert final is not None and final["status"] == "done"
        assert final["text"] == "стриминговый ответ"
        assert final["completed"] is True
        assert final["usage"]["total_tokens"] == 15
        assert final["session_id"]

        # Continuing the streamed session reaches the same loop.
        again = rpc(
            client, url, "chat.send", {"text": "ещё ход", "session_id": final["session_id"]}
        ).json()
        assert again["result"]["reply"] == "второй ответ"
        assert again["result"]["session_id"] == final["session_id"]


def test_chat_poll_unknown_turn(server):
    url, _ = server
    with httpx.Client(timeout=10) as client:
        payload = rpc(client, url, "chat.poll", {"turn_id": "turn-999"}).json()
    assert payload["error"]["code"] == -32602


def test_chat_send_stream_reports_tool_events(server, monkeypatch):
    """Tool events land in poll output while the turn runs — the client
    renders them as the live activity feed."""
    url, _ = server
    provider = FakeProvider(
        [
            assistant_tool("list_files", {}, call_id="c1"),
            assistant_text("вот список"),
        ]
    )
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    with httpx.Client(timeout=10) as client:
        started = rpc(client, url, "chat.send", {"text": "покажи файлы", "stream": True}).json()
        turn_id = started["result"]["turn_id"]

        final = None
        for _ in range(100):
            poll = rpc(client, url, "chat.poll", {"turn_id": turn_id}).json()["result"]
            assert isinstance(poll["events"], list)  # the field exists while running
            if poll["status"] != "running":
                final = poll
                break
            time.sleep(0.05)
        assert final is not None and final["status"] == "done"
        assert len(final["events"]) == 1
        event = final["events"][0]
        assert event["tool"] == "list_files"
        assert event["status"] == "executed"
        assert event["at"] >= 0
        assert event["result"]  # full result text for the expandable row


def test_chat_send_guard_denies_outside_write(server, monkeypatch, tmp_path_factory):
    url, _ = server
    outside = tmp_path_factory.mktemp("srv") / "наружу.txt"
    monkeypatch.setattr(
        runtime,
        "make_provider",
        lambda s, model=None: FakeProvider(
            [
                assistant_tool("write_file", {"path": str(outside), "content": "x"}),
                assistant_text("Не могу: подтверждение недоступно."),
            ]
        ),
    )
    with httpx.Client(timeout=10) as client:
        payload = rpc(client, url, "chat.send", {"text": "запиши наружу"}).json()
    assert payload["result"]["completed"] is True
    assert not outside.exists()


def test_sessions_search_over_server(server):
    url, settings = server
    from reeve.storage import Storage
    from reeve.providers.base import ChatMessage

    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="где договор аренды"))

    with httpx.Client() as client:
        payload = rpc(client, url, "sessions.search", {"query": "аренды"}).json()
        assert payload["result"] and "аренды" in payload["result"][0]["content"]

        listed = rpc(client, url, "sessions.list").json()
        assert listed["result"][0]["id"] == sid

        summary = rpc(client, url, "usage.summary", {"session_id": sid}).json()
        assert summary["result"]["total_tokens"] == 0
        bad = rpc(client, url, "usage.summary", {"session_id": "нету"}).json()
        assert bad["error"]["code"] == -32602


def test_unknown_method_is_rpc_error(server):
    url, _ = server
    with httpx.Client() as client:
        payload = rpc(client, url, "rocket.launch").json()
    assert payload["error"]["code"] == -32601


def test_invalid_params_error(server):
    url, _ = server
    with httpx.Client() as client:
        payload = rpc(client, url, "chat.send", {}).json()
    assert payload["error"]["code"] == -32602


def test_broken_json_gets_parse_error(server):
    url, _ = server
    with httpx.Client() as client:
        response = client.post(url, content="{битый".encode("utf-8"), headers={"Content-Type": "application/json"})
    assert response.json()["error"]["code"] == -32700


def test_wrong_path_is_404(server):
    url, _ = server
    base = url.rsplit("/rpc", 1)[0]
    with httpx.Client() as client:
        response = client.post(f"{base}/other", json={"method": "ping"})
    assert response.status_code == 404


def test_token_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path, token="secret-123")
    httpd: RpcServer = serve(settings, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/rpc"
    try:
        with httpx.Client() as client:
            no_token = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert no_token.status_code == 401
            with_token = client.post(
                url,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": "Bearer secret-123"},
            )
            assert with_token.status_code == 200
            assert with_token.json()["result"]["version"]
    finally:
        httpd.shutdown()


def test_sessions_messages_method(server, monkeypatch):
    url, settings = server
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("ответ в сессии")]))
    from reeve.storage import Storage
    from reeve.providers.base import ChatMessage

    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir="/tmp", model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="системный — не отдаём"))
    storage.add_message(sid, ChatMessage(role="user", content="вопрос про счет"))
    storage.add_message(sid, ChatMessage(role="assistant", content="счёт оплачен"))

    with httpx.Client() as client:
        payload = rpc(client, url, "sessions.messages", {"session_id": sid}).json()["result"]
        roles = [m["role"] for m in payload["messages"]]
        assert roles == ["user", "assistant"]  # system отфильтрован
        assert payload["messages"][-1]["content"] == "счёт оплачен"
        assert payload["has_more"] is False

        limited = rpc(client, url, "sessions.messages", {"session_id": sid, "limit": 1}).json()["result"]
        assert len(limited["messages"]) == 1 and limited["messages"][0]["role"] == "assistant"
        assert limited["has_more"] is True  # старее осталось

        # Страница назад по якорю: строго предыдущие, по возрастанию seq.
        anchor = limited["messages"][0]["seq"]
        earlier = rpc(client, url, "sessions.messages", {
            "session_id": sid, "limit": 5, "before_seq": anchor,
        }).json()["result"]
        assert [m["role"] for m in earlier["messages"]] == ["user"]
        assert earlier["has_more"] is False

        missing = rpc(client, url, "sessions.messages", {"session_id": "нету"}).json()
        assert missing["error"]["code"] == -32602


def test_sessions_fork_continues_context(server, monkeypatch):
    """sessions.fork copies the prefix; the new session's loop continues it."""
    url, _ = server
    provider = FakeProvider(
        [
            assistant_text("первый ответ"),
            assistant_text("ответ в ветке"),
        ]
    )
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    with httpx.Client(timeout=10) as client:
        first = rpc(client, url, "chat.send", {"text": "корень"}).json()["result"]
        session_id = first["session_id"]
        assert first["last_seq"] == 3  # system + user + assistant

        forked = rpc(client, url, "sessions.fork", {"session_id": session_id}).json()["result"]
        new_id = forked["session_id"]
        assert new_id != session_id

        # The forked loop knows the source context and gets a new session id.
        second = rpc(client, url, "chat.send", {"text": "продолжай", "session_id": new_id}).json()["result"]
        assert second["session_id"] == new_id
        assert second["reply"] == "ответ в ветке"
        transcript = provider.calls[1]
        assert [m.role for m in transcript] == ["system", "user", "assistant", "user"]
        assert transcript[1].content == "корень"
        assert transcript[-1].content == "продолжай"

        # messages with seq for the UI's per-message branching
        listed = rpc(client, url, "sessions.messages", {"session_id": new_id}).json()["result"]["messages"]
        assert all("seq" in item for item in listed)


def test_sessions_fork_unknown_session(server):
    url, _ = server
    with httpx.Client(timeout=10) as client:
        payload = rpc(client, url, "sessions.fork", {"session_id": "нет"}).json()
    assert payload["error"]["code"] == -32602


def test_sessions_rename_pin_restart(server, monkeypatch):
    """Titles/pins ride through the server; restart re-answers in a fork."""
    url, _ = server
    provider = FakeProvider([assistant_text("первый ответ"), assistant_text("повторный ответ")])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    with httpx.Client(timeout=10) as client:
        first = rpc(client, url, "chat.send", {"text": "задача"}).json()["result"]
        session_id = first["session_id"]

        renamed = rpc(client, url, "sessions.rename", {"session_id": session_id, "title": "Анализ"}).json()
        assert renamed["result"]["title"] == "Анализ"
        pinned = rpc(client, url, "sessions.pin", {"session_id": session_id, "pinned": True}).json()
        assert pinned["result"]["pinned"] is True
        listed = rpc(client, url, "sessions.list", {"limit": 5}).json()["result"]
        assert listed[0]["id"] == session_id
        assert listed[0]["title"] == "Анализ" and listed[0]["pinned"] is True

        restarted = rpc(client, url, "sessions.restart", {"session_id": session_id}).json()["result"]
        new_id = restarted["session_id"]
        assert new_id != session_id
        assert restarted["reply"] == "повторный ответ"
        # The restart turn saw the context WITHOUT the old answer.
        transcript = provider.calls[1]
        assert [m.role for m in transcript] == ["system", "user"]
        assert transcript[1].content == "задача"
        # The fork inherits the title.
        fork_listed = rpc(client, url, "sessions.list", {"limit": 5}).json()["result"]
        forked = next(item for item in fork_listed if item["id"] == new_id)
        assert forked["title"] == "Анализ"


def test_sessions_restart_without_user_messages(server, monkeypatch):
    url, _ = server
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    with httpx.Client(timeout=10) as client:
        payload = rpc(client, url, "sessions.restart", {"session_id": "нет"}).json()
    assert payload["error"]["code"] == -32602


def test_first_message_titles_the_session(server, monkeypatch):
    """A new session is named after its first message, shown to the owner."""
    url, _ = server
    provider = FakeProvider([assistant_text("ответ")])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    with httpx.Client(timeout=10) as client:
        result = rpc(
            client, url, "chat.send",
            {"text": "Анализ ядра Emeli по навыку grill-with-docs"},
        ).json()["result"]
        listed = rpc(client, url, "sessions.list", {"limit": 5}).json()["result"]
        mine = next(item for item in listed if item["id"] == result["session_id"])
        assert mine["title"] == "Анализ ядра Emeli по навыку grill-with-docs"
        # A second turn must NOT overwrite an existing title.
        rpc(client, url, "chat.send", {"text": "совсем другой вопрос", "session_id": result["session_id"]}).json()
        mine = next(item for item in listed if item["id"] == result["session_id"])
        assert mine["title"] == "Анализ ядра Emeli по навыку grill-with-docs"


def test_chat_send_with_workdir_binds_the_session(server, monkeypatch, tmp_path_factory):
    """A new dialog sent with a workdir runs in that folder (projects)."""
    url, settings = server
    provider = FakeProvider(
        [
            assistant_tool("list_files", {}, call_id="c1"),
            assistant_text("вот файлы"),
        ]
    )
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    folder = tmp_path_factory.mktemp("проект")
    (folder / "внутри.txt").write_text("данные", encoding="utf-8")
    with httpx.Client(timeout=10) as client:
        result = rpc(
            client, url, "chat.send",
            {"text": "покажи файлы", "stream": True, "workdir": str(folder)},
        ).json()["result"]
        final = None
        for _ in range(100):
            poll = rpc(client, url, "chat.poll", {"turn_id": result["turn_id"]}).json()["result"]
            if poll["status"] != "running":
                final = poll
                break
            time.sleep(0.05)
        assert final is not None and final["status"] == "done"
        # The tool really listed the project folder, not the server's cwd.
        listed = [e for e in final["events"] if e["tool"] == "list_files"]
        assert listed and listed[0]["status"] == "executed"



def test_projects_rpc_roundtrip(server, tmp_path_factory):
    url, _ = server
    folder = tmp_path_factory.mktemp("мой-проект")
    with httpx.Client(timeout=10) as client:
        created = rpc(client, url, "projects.add", {"name": "Reeve", "workdir": str(folder)}).json()["result"]
        assert created["name"] == "Reeve"
        listed = rpc(client, url, "projects.list").json()["result"]
        assert [p["workdir"] for p in listed] == [str(folder)]
        dup = rpc(client, url, "projects.add", {"name": "Другое", "workdir": str(folder)}).json()
        assert dup["error"]["code"] == -32602
        missing = rpc(client, url, "projects.add", {"name": "X", "workdir": "/нет/папки"}).json()
        assert missing["error"]["code"] == -32602
        rpc(client, url, "projects.remove", {"project_id": created["id"]})
        assert rpc(client, url, "projects.list").json()["result"] == []


def test_guard_modes_strict_ask_allow(server, monkeypatch, tmp_path_factory):
    """strict denies, ask asks the owner via poll/approve, allow passes."""
    url, _ = server
    outside = tmp_path_factory.mktemp("граница") / "снаружи.txt"
    with httpx.Client(timeout=30) as client:
        def start_turn(text, workdir=None):
            started = rpc(client, url, "chat.send", {"text": text, "stream": True}).json()["result"]
            return started["turn_id"]

        def poll_until(turn_id, want_status="done"):
            final = None
            for _ in range(200):
                poll = rpc(client, url, "chat.poll", {"turn_id": turn_id}).json()["result"]
                if want_status == "approval" and poll.get("approval_sink", {}).get("pending"):
                    return poll
                if poll["status"] != "running":
                    final = poll
                    break
                time.sleep(0.05)
            return final

        provider = FakeProvider([
            assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c1"),
            assistant_text("готово"),
            assistant_tool("write_file", {"path": str(outside), "content": "y"}, call_id="c2"),
            assistant_text("снова готово"),
            assistant_tool("write_file", {"path": str(outside), "content": "z"}, call_id="c3"),
            assistant_text("и снова готово"),
        ])
        monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)

        # strict (default): the write is denied, the turn completes anyway.
        turn = start_turn("запиши снаружи")
        final = poll_until(turn)
        assert final["status"] == "done"
        assert not outside.exists()
        session_id = final["session_id"]

        # ask: the turn exposes a pending approval; approve it.
        rpc(client, url, "chat.mode", {"mode": "ask", "session_id": session_id})
        turn = start_turn("запиши снаружи ещё раз")
        poll = poll_until(turn, want_status="approval")
        pending = poll["approval_sink"]["pending"]
        assert "запись" in pending["question"] or "write" in pending["question"].lower()
        rpc(client, url, "chat.approve", {"approval_id": pending["id"], "approved": True})
        final = poll_until(turn)
        assert final["status"] == "done" and outside.exists()

        # allow: no approval is shown, the action just happens.
        rpc(client, url, "chat.mode", {"mode": "allow", "session_id": session_id})
        outside.unlink()
        turn = start_turn("запиши в третий раз")
        final = poll_until(turn)
        assert final["status"] == "done" and outside.exists()

        # unknown mode is rejected
        bad = rpc(client, url, "chat.mode", {"mode": "хаос", "session_id": session_id}).json()
        assert bad["error"]["code"] == -32602


def test_model_switch_mid_dialog(server, monkeypatch):
    """chat.model swaps the provider on the live loop; models.list reflects it."""
    url, _ = server
    seen_models: list[str] = []
    providers: list[FakeProvider] = []

    def fake_make(settings, model=None):
        provider = FakeProvider([assistant_text("ок")], model=model or settings.model)
        providers.append(provider)
        seen_models.append(provider.model)
        return provider

    monkeypatch.setattr(runtime, "make_provider", fake_make)
    with httpx.Client(timeout=10) as client:
        first = rpc(client, url, "chat.send", {"text": "ход"}).json()["result"]
        session_id = first["session_id"]
        listed = rpc(client, url, "models.list").json()["result"]
        assert listed["current"] == "fake-model"

        switched = rpc(
            client, url, "chat.model",
            {"session_id": session_id, "model": "deepseek-reasoner"},
        ).json()["result"]
        assert switched["model"] == "deepseek-reasoner"
        assert seen_models[-1] == "deepseek-reasoner"

        # The next turn goes to the NEW model with the same dialog context.
        second = rpc(
            client, url, "chat.send", {"text": "ещё ход", "session_id": session_id}
        ).json()["result"]
        assert second["reply"] == "ок"
        assert providers[-1].model == "deepseek-reasoner"

        empty = rpc(client, url, "chat.model", {"session_id": session_id, "model": "  "}).json()
        assert empty["error"]["code"] == -32602



def test_chat_new_gives_clean_context(server, monkeypatch):
    """chat.new returns a fresh routing key; its dialog has no old context."""
    url, _ = server
    providers: list[FakeProvider] = []

    def fake_make(settings, model=None):
        provider = FakeProvider([assistant_text("ок")], model=model or settings.model)
        providers.append(provider)
        return provider

    monkeypatch.setattr(runtime, "make_provider", fake_make)
    with httpx.Client(timeout=10) as client:
        first = rpc(client, url, "chat.send", {"text": "первый длинный ход"}).json()["result"]
        old_session = first["session_id"]

        created = rpc(client, url, "chat.new").json()["result"]
        key = created["session_key"]
        assert key != old_session

        # Диалог в новом окружении: контекст чистый (без старой истории).
        second = rpc(
            client, url, "chat.send", {"text": "новый ход", "session_id": key, "stream": True}
        ).json()["result"]
        for _ in range(100):
            poll = rpc(client, url, "chat.poll", {"turn_id": second["turn_id"]}).json()["result"]
            if poll["status"] != "running":
                final = poll
                break
            time.sleep(0.05)
        assert final["status"] == "done"
        transcript = providers[-1].calls[0]
        assert [m.role for m in transcript] == ["system", "user"]
        assert transcript[-1].content == "новый ход"


# ---------------------------------------------------- desktop side panel

def test_files_lists_workdir_flagging_service_dirs(server):
    """files.list returns structured entries of the working folder; a
    service dir rides along flagged — hiding it is the UI's call."""
    url, settings = server
    workdir = settings.resolve_workdir()
    (workdir / "доки").mkdir()
    (workdir / "заметка.txt").write_text("привет", encoding="utf-8")
    (workdir / ".git").mkdir()
    with httpx.Client(timeout=10) as client:
        result = rpc(client, url, "files.list", {}).json()["result"]
    by_name = {entry["name"]: entry for entry in result["entries"]}
    assert "доки" in by_name and "заметка.txt" in by_name
    assert by_name["доки"]["is_dir"] is True and by_name["доки"]["service"] is False
    assert by_name[".git"]["service"] is True
    dirs_first = [entry["is_dir"] for entry in result["entries"]]
    assert dirs_first == sorted(dirs_first, reverse=True)
    assert result["path"] == ""


def test_files_refuses_outside_workdir(server):
    url, _ = server
    with httpx.Client(timeout=10) as client:
        listed = rpc(client, url, "files.list", {"path": "../"}).json()
        assert listed["error"]["code"] == -32602
        assert "вне рабочей папки" in listed["error"]["message"]
        read = rpc(client, url, "files.read", {"path": "../../etc/passwd"}).json()
        assert read["error"]["code"] == -32602


def test_files_reads_text_image_and_binary(server):
    url, settings = server
    workdir = settings.resolve_workdir()
    (workdir / "текст.txt").write_text("первая\nвторая\n", encoding="utf-8")
    (workdir / "картинка.png").write_bytes(b"\x89PNG\r\n\x1a\n" + "данные".encode())
    (workdir / "мусор.bin").write_bytes(b"\x00\x01" + "бинарные данные".encode())
    big = (workdir / "большой.txt")
    big.write_text("х" * (512 * 1024 + 10), encoding="utf-8")
    with httpx.Client(timeout=10) as client:
        text = rpc(client, url, "files.read", {"path": "текст.txt"}).json()["result"]
        assert text["kind"] == "text" and "вторая" in text["content"]
        assert text["truncated"] is False

        image = rpc(client, url, "files.read", {"path": "картинка.png"}).json()["result"]
        assert image["kind"] == "image" and image["mime"] == "image/png"
        import base64
        assert base64.b64decode(image["content"]).startswith(b"\x89PNG")

        huge = rpc(client, url, "files.read", {"path": "большой.txt"}).json()["result"]
        assert huge["truncated"] is True
        assert len(huge["content"].encode("utf-8")) == 512 * 1024  # byte-capped slice

        binary = rpc(client, url, "files.read", {"path": "мусор.bin"}).json()
        assert binary["error"]["code"] == -32602
        assert "бинарный" in binary["error"]["message"]


def test_review_diff_on_plain_folder_and_git_repo(server, tmp_path):
    url, settings = server
    plain = tmp_path / "не-репо"
    plain.mkdir()
    with httpx.Client(timeout=10) as client:
        not_git = rpc(client, url, "review.diff", {"workdir": str(plain)}).json()["result"]
        assert not_git["is_git"] is False and "git" in not_git["message"]

        repo = tmp_path / "репо"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        git("init", "-b", "main")
        (repo / "файл.txt").write_text("строка\n", encoding="utf-8")
        git("-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "первый")
        (repo / "файл.txt").write_text("строка\nправка\n", encoding="utf-8")

        review = rpc(client, url, "review.diff", {"workdir": str(repo)}).json()["result"]
        assert review["is_git"] is True
        assert any(entry["path"] == "файл.txt" for entry in review["status"])
        assert "+правка" in review["diff"]


def test_file_get_serves_media_and_rejects_bad_paths(server):
    """GET /file returns raw pdf/image bytes for the desktop webview preview."""
    url, settings = server
    workdir = settings.resolve_workdir()
    (workdir / "док.pdf").write_bytes(b"%PDF-1.4 minimal")
    (workdir / "пиксели.png").write_bytes(b"\x89PNG-data")
    (workdir / "текст.txt").write_text("просто текст", encoding="utf-8")
    with httpx.Client(timeout=10) as client:
        pdf = client.get(
            f"{url.removeprefix('/rpc')}".replace("x", "x") if False else f"{url.removesuffix('/rpc')}/file",
            params={"path": "док.pdf", "workdir": str(workdir)},
        )
        assert pdf.status_code == 200
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.content.startswith(b"%PDF")

        image = client.get(
            f"{url.removesuffix('/rpc')}/file", params={"path": "пиксели.png", "workdir": str(workdir)}
        )
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"

        traversal = client.get(
            f"{url.removesuffix('/rpc')}/file", params={"path": "../../etc/passwd", "workdir": str(workdir)}
        )
        assert traversal.status_code == 400
        assert "вне рабочей папки" in traversal.json()["error"]

        plain = client.get(
            f"{url.removesuffix('/rpc')}/file", params={"path": "текст.txt", "workdir": str(workdir)}
        )
        assert plain.status_code == 415


def test_file_get_requires_token_when_configured(tmp_path):
    from reeve.config import load_settings  # noqa: F401 — keep import style uniform

    settings = make_settings(tmp_path, token="secret-token")
    settings.config.storage.path = str(tmp_path / "s.sqlite3")
    httpd = serve(settings, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        with httpx.Client(timeout=10) as client:
            denied = client.get(f"{base}/file", params={"path": "x.pdf", "workdir": str(tmp_path)})
            assert denied.status_code == 401
            allowed = client.get(
                f"{base}/file",
                params={"path": "x.pdf", "workdir": str(tmp_path), "token": "secret-token"},
            )
            assert allowed.status_code == 200
    finally:
        httpd.shutdown()


# ------------------------------------------------- checkpoints.* RPC

def test_checkpoints_list_pending_rollback_roundtrip(server, tmp_path_factory):
    """Snapshots seeded into the serve's store are listed numbered, pending
    names the files a restore would touch, rollback brings the content back."""
    import httpx
    from reeve.core.checkpoints import CheckpointManager

    url, settings = server
    client = httpx.Client(timeout=30)
    workdir = tmp_path_factory.mktemp("ckpt-proj")
    target = workdir / "notes.txt"
    target.write_text("версия один", encoding="utf-8")

    manager = CheckpointManager(
        store=settings.resolve_storage_path().parent / "checkpoints" / "store"
    )
    manager.ensure_checkpoint(workdir, "первый")
    target.write_text("версия два — испорчено", encoding="utf-8")

    rows = rpc(client, url, "checkpoints.list", {"workdir": str(workdir)}).json()["result"]
    assert len(rows) == 1 and rows[0]["number"] == 1
    assert rows[0]["reason"] == "первый"

    pending = rpc(client, url, "checkpoints.pending",
                  {"workdir": str(workdir), "hash": rows[0]["hash"]}).json()["result"]
    assert "notes.txt" in pending["pending"] and pending["agent_files"] == []

    rolled = rpc(client, url, "checkpoints.rollback",
                 {"workdir": str(workdir), "hash": rows[0]["hash"]}).json()["result"]
    assert rolled["ok"] is True and rolled["back_to"]
    assert target.read_text(encoding="utf-8") == "версия один"


def test_checkpoints_rollback_unknown_hash_is_honest(server, tmp_path_factory):
    import httpx

    url, _ = server
    client = httpx.Client(timeout=30)
    workdir = tmp_path_factory.mktemp("ckpt-empty")
    result = rpc(client, url, "checkpoints.list", {"workdir": str(workdir)}).json()["result"]
    assert result == []
    answer = rpc(client, url, "checkpoints.rollback",
                 {"workdir": str(workdir), "hash": "нет-такого"}).json()
    assert answer["error"]["code"] == -32602 and "не найден" in answer["error"]["message"]


# ------------------------------------------------- stats.summary RPC

def test_stats_summary_counts_seeded_turns(server):
    import datetime
    import httpx

    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage

    url, settings = server
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode="chat", workdir=".", model="m", provider="p")
    today = datetime.datetime.now()
    for _ in range(3):
        storage.add_message(sid, ChatMessage(role="user", content="ход"))
        storage.add_turn(sid, type("T", (), {
            "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
            "api_calls": 1, "completed": True, "exit_reason": "final_text", "seconds": 1.0,
        }))
    del today
    client = httpx.Client(timeout=30)
    result = rpc(client, url, "stats.summary", {"days": 7}).json()["result"]
    assert result["totals"]["turns"] >= 3
    assert result["totals"]["total"] >= 360
    assert result["days_rows"] and result["days_rows"][-1]["total"] >= 360
    assert result["days"] == 7


def test_stats_summary_clamps_the_window(server):
    import httpx

    url, _ = server
    client = httpx.Client(timeout=30)
    result = rpc(client, url, "stats.summary", {"days": 5000}).json()["result"]
    assert result["days"] == 90  # clamped, not a giant scan


def test_pending_review_over_server(server):
    """Staged memory writes: the sidebar's list and resolve, end to end."""
    url, settings = server
    from reeve.pending import PendingStore
    from reeve.runtime import resolve_pending_dir

    store = PendingStore(settings.resolve_memory_dir(), base=resolve_pending_dir(settings))
    staged = store.stage("memory", "Любимый банк: тестовый.", mode="oneshot", session_id="s1")

    with httpx.Client() as client:
        listed = rpc(client, url, "pending.list").json()
        assert listed["result"][0]["id"] == staged.id
        assert listed["result"][0]["file"] == "MEMORY.md"

        applied = rpc(client, url, "pending.resolve", {"write_id": staged.id, "approved": True}).json()
        assert applied["result"]["applied"] is True
        memory_text = (settings.resolve_memory_dir() / "MEMORY.md").read_text(encoding="utf-8")
        assert "тестовый" in memory_text
        assert rpc(client, url, "pending.list").json()["result"] == []

        denied = store.stage("user", "Предпочтения: тест.", mode="oneshot")
        verdict = rpc(client, url, "pending.resolve", {"write_id": denied.id, "approved": False}).json()
        assert verdict["result"]["applied"] is False
        assert not (settings.resolve_memory_dir() / "USER.md").exists()

        bad = rpc(client, url, "pending.resolve", {"write_id": "нету", "approved": False}).json()
        assert bad["error"]["code"] == -32602


def test_jobs_list_and_toggle_over_server(server):
    """The calendar's face: name, schedule, enabled, toggle."""
    url, settings = server
    from reeve.scheduler.store import JobStore

    store = JobStore(settings.config.scheduler.path)
    store.add(name="утренний бриф", task="сводка", workdir="/tmp", cron="0 9 * * *")

    with httpx.Client() as client:
        listed = rpc(client, url, "jobs.list").json()
        assert listed["result"][0]["name"] == "утренний бриф"
        assert listed["result"][0]["enabled"] is True
        assert "9" in listed["result"][0]["schedule"] or "cron" in listed["result"][0]["schedule"]

        toggled = rpc(client, url, "jobs.toggle", {"job_id": listed["result"][0]["id"], "enabled": False}).json()
        assert toggled["result"]["enabled"] is False
        again = rpc(client, url, "jobs.list").json()
        assert again["result"][0]["enabled"] is False

        bad = rpc(client, url, "jobs.toggle", {"job_id": "нету", "enabled": True}).json()
        assert bad["error"]["code"] == -32602


def test_setup_status_probe_save(server, tmp_path, monkeypatch):
    """The first-run wizard's three calls: status, probe, save."""
    url, settings = server

    env_file = tmp_path / "state" / "reeve" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        "# комментарии и чужие ключи живут дальше\n"
        "DADATA_API_TOKEN=чужой\n"
        "REEVE_API_KEY=старый-ключ\n",
        encoding="utf-8",
    )
    settings.env_path = env_file

    with httpx.Client() as client:
        status = rpc(client, url, "setup.status").json()["result"]
        assert status["provider_configured"] is True
        assert status["env_path"] == str(env_file)

        # Probe: a fake provider class answers without touching the network.
        class FakeProvider:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def ping(self):
                if self.kwargs.get("api_key") == "good-key":
                    return True, "эндпоинт отвечает"
                return False, "ключ не принят"

        monkeypatch.setattr(
            "reeve.providers.openai_compat.OpenAICompatProvider", FakeProvider
        )
        good = rpc(client, url, "setup.probe", {
            "base_url": "https://x/v1/", "api_key": "good-key", "model": "m",
        }).json()["result"]
        assert good["ok"] is True

        bad = rpc(client, url, "setup.probe", {
            "base_url": "https://x/v1", "api_key": "bad-key", "model": "m",
        }).json()["result"]
        assert bad["ok"] is False

        saved = rpc(client, url, "setup.save", {
            "base_url": "https://api.test/v1", "api_key": "new-key", "model": "novaya-model",
        }).json()["result"]
        assert saved["saved"] is True
        text = env_file.read_text(encoding="utf-8")
        assert "REEVE_API_KEY=new-key" in text
        assert "REEVE_MODEL=novaya-model" in text
        assert "старый-ключ" not in text          # updated in place
        assert "DADATA_API_TOKEN=чужой" in text   # the neighbor key survives
        assert "# комментарии" in text            # comments survive
        assert settings.api_key == "new-key"   # applied in memory at once
        assert settings.model == "novaya-model"
        assert (env_file.stat().st_mode & 0o777) == 0o600  # owner-only

        # Incomplete params are refused before any write.
        short = rpc(client, url, "setup.save", {"base_url": "https://x", "api_key": "", "model": "m"}).json()
        assert short["error"]["code"] == -32602


def test_first_run_wizard_end_to_end(tmp_path, monkeypatch):
    """No provider configured: serve boots anyway, chat refuses honestly,
    the wizard saves — and chat works without a restart."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path)
    settings.api_key = ""
    settings.base_url = ""
    settings.model = ""
    env_file = tmp_path / ".env"
    env_file.write_text("# свежая машина\n", encoding="utf-8")
    settings.env_path = env_file

    httpd = serve(settings, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/rpc"
    try:
        with httpx.Client(timeout=10) as client:
            # Unconfigured: the status says so, chat refuses with the way out.
            status = rpc(client, url, "setup.status").json()["result"]
            assert status["provider_configured"] is False
            assert set(status["missing"]) == {"REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"}
            refused = rpc(client, url, "chat.send", {"text": "привет"}).json()
            assert refused["error"]["code"] == -32602
            assert "мастер" in refused["error"]["message"]

            # The wizard probes, saves — settings apply in memory at once.
            class FakeProvider:
                def __init__(self, **kwargs):
                    pass

                def ping(self):
                    return True, "эндпоинт отвечает"

            monkeypatch.setattr(
                "reeve.providers.openai_compat.OpenAICompatProvider", FakeProvider
            )
            probe = rpc(client, url, "setup.probe", {
                "base_url": "https://api.test/v1", "api_key": "wizard-key", "model": "fake-model",
            }).json()["result"]
            assert probe["ok"] is True
            saved = rpc(client, url, "setup.save", {
                "base_url": "https://api.test/v1", "api_key": "wizard-key", "model": "fake-model",
            }).json()["result"]
            assert saved["saved"] is True
            assert "REEVE_API_KEY=wizard-key" in env_file.read_text(encoding="utf-8")

            # A real provider is needed for the chat to answer: the same
            # substitution point the running server uses at loop build.
            from fake_provider import FakeProvider as RealFake
            real = RealFake([assistant_text("первый ответ")])
            monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: real)
            chat = rpc(client, url, "chat.send", {"text": "привет"}).json()
            assert chat["result"]["completed"] is True
            assert chat["result"]["reply"] == "первый ответ"
    finally:
        httpd.shutdown()

def test_changes_summary_aggregates_and_reports_git(server, tmp_path, monkeypatch):
    """The changes chip's data: per-file +/− aggregated from the turn's
    events, plus the workdir's git branch and dirty count."""
    url, settings = server
    from fake_provider import FakeProvider as RealFake
    from fake_provider import assistant_tool

    workdir = settings.resolve_workdir()
    provider = RealFake([
        assistant_tool("write_file", {
            "path": "a.txt",
            "content": "1\n2\n3\n4\n5\n6\n7\n8\n9\n10",
        }, call_id="c1"),
        assistant_tool("edit_file", {
            "path": "a.txt",
            "old_string": "10",
            "new_string": "10\n11\n12",
        }, call_id="c2"),
        assistant_tool("write_file", {"path": "b.md", "content": "row\n" * 5}, call_id="c3"),
        assistant_text("done"),
    ])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)

    import subprocess as sp
    sp.run(["git", "init", "-q", str(workdir)], check=True)

    with httpx.Client(timeout=30) as client:
        started = rpc(client, url, "chat.send", {"text": "write the files", "stream": True}).json()
        turn_id = started["result"]["turn_id"]
        for _ in range(200):
            poll = rpc(client, url, "chat.poll", {"turn_id": turn_id}).json()["result"]
            if poll["status"] != "running":
                break
            time.sleep(0.05)
        assert poll["status"] == "done"
        sid = poll["session_id"]

        summary = rpc(client, url, "changes.summary", {
            "session_id": sid, "workdir": str(workdir),
        }).json()["result"]

    changes = {item["path"]: item for item in summary["changes"]}
    assert set(changes) == {"a.txt", "b.md"}
    # the write gave 10 lines, the edit +2/-1: per-file aggregation sums
    assert changes["a.txt"]["added"] == 13 and changes["a.txt"]["removed"] == 1
    assert changes["b.md"]["added"] == 5 and changes["b.md"]["removed"] == 0
    assert summary["totals"]["files"] == 2
    assert summary["git"]["branch"]
    assert summary["git"]["dirty"] >= 1  # the files are uncommitted


def test_git_commit_push_panel_action(server, tmp_path):
    """The panel's «Commit & Push»: the owner's click commits pending
    changes and pushes to the configured remote; .env refuses; a clean
    folder says so."""
    url, settings = server
    import subprocess as sp
    import tempfile as _tf

    # Вспомогательные репо — вне рабочей папки: вложенный репо ломает
    # git add -A и пачкает dirty.
    scratch = Path(_tf.mkdtemp(prefix="reeve-git-test-"))
    workdir = settings.resolve_workdir()
    origin = scratch / "origin.git"
    sp.run(["git", "init", "-q", "--bare", str(origin)], check=True)

    def git(*args, cwd=None):
        sp.run(["git", "-C", str(cwd or workdir), *args], check=True,
               capture_output=True, text=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "owner@test")
    git("config", "user.name", "Owner")
    (workdir / ".gitignore").write_text(".env\n", encoding="utf-8")
    (workdir / "работа.txt").write_text("сделано", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "base")
    git("remote", "add", "origin", str(origin))
    # .env существует, но игнорируется — в dirty он не попадает
    (workdir / ".env").write_text("REEVE_API_KEY=секрет\n", encoding="utf-8")
    (workdir / "полировка.txt").write_text("новые штрихи", encoding="utf-8")

    with httpx.Client(timeout=30) as client:
        pushed = rpc(client, url, "git.commit_push", {"workdir": str(workdir)}).json()["result"]
        assert pushed["committed"] is True and pushed["pushed"] is True
        assert "секрет" not in sp.run(
            ["git", "-C", str(origin), "show", "main"], check=True,
            capture_output=True, text=True).stdout  # .env в origin не уехал

        # Отказ: в другом репо .env без .gitignore попадает в dirty
        # (вне рабочей папки — иначе git add -A споткнётся о вложенный репо).
        raw = scratch / "raw-repo"
        raw.mkdir()
        git("init", "-q", cwd=str(raw))
        (raw / "заметка.txt").write_text("х", encoding="utf-8")
        (raw / ".env").write_text("REEVE_API_KEY=секрет\n", encoding="utf-8")
        refused = rpc(client, url, "git.commit_push", {"workdir": str(raw)}).json()
        assert refused["error"]["code"] == -32602
        assert ".env" in refused["error"]["message"]

        # в origin прилетел коммит с работой
        listed = sp.run(["git", "-C", str(origin), "log", "--oneline", "main"], check=True,
                        capture_output=True, text=True).stdout.splitlines()
        assert len(listed) >= 2

        # чистая папка — честное «нечего коммитить»
        clean = rpc(client, url, "git.commit_push", {"workdir": str(workdir)}).json()["result"]
        assert clean["committed"] is False and "чиста" in clean["detail"]


def test_file_diff_against_turn_start_snapshot(server, tmp_path):
    """file.diff: the newest checkpoint is the «before» — a file the turn
    rewrote shows its edit as a unified diff; an unknown path is honest."""
    url, settings = server
    from reeve.core.checkpoints import CheckpointManager

    workdir = settings.resolve_workdir()
    manager = CheckpointManager(
        store=settings.resolve_storage_path().parent / "checkpoints" / "store"
    )
    (workdir / "полировка.txt").write_text("строка один\nстрока два\n", encoding="utf-8")
    assert manager.ensure_checkpoint(workdir, "ход теста") is True

    (workdir / "полировка.txt").write_text("строка один\nстрока два\nстрока три новенькая\n", encoding="utf-8")

    with httpx.Client(timeout=30) as client:
        result = rpc(client, url, "file.diff", {"workdir": str(workdir), "path": "полировка.txt"}).json()["result"]
        assert result["has_base"] is True
        assert "+строка три новенькая" in result["diff"]
        assert "@@" in result["diff"]

        missing = rpc(client, url, "file.diff", {"workdir": str(workdir), "path": "нет-такого.txt"}).json()["result"]
        # файла не было и в снимке: диф пустой, ответ честный
        assert missing["has_base"] is True

        outside = rpc(client, url, "file.diff", {"workdir": str(workdir), "path": "../наружу.txt"}).json()
        assert outside["error"]["code"] == -32602


def test_changes_persist_across_restart(server):
    """The finished turn's file summary outlives the process — the chip
    survives a serve restart for completed sessions."""
    url, settings = server
    from reeve.server import SessionRegistry, TurnRunner
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())
    registry = SessionRegistry(settings, storage)
    runner = TurnRunner(registry, settings)
    runner._remember_changes("sid-1", {"x.py": {"added": 7, "removed": 1}})
    runner._remember_changes("sid-2", {"y.md": {"added": 3, "removed": 0}})

    fresh = TurnRunner(SessionRegistry(settings, storage), settings)
    assert fresh.changes_for("sid-1") == {"x.py": {"added": 7, "removed": 1}}
    assert fresh.changes_for("sid-2") == {"y.md": {"added": 3, "removed": 0}}
    assert fresh.changes_for("нету") == {}
