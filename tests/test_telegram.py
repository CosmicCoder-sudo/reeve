"""Telegram gateway tests: the Bot API is mocked, no network is used.

Scenarios: owner binding (strangers are ignored silently), the dialog
turn, guard confirmation with inline buttons (allow / deny / timeout),
built-in commands, long-message chunking and scheduled-job delivery.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.gateways.telegram as tg  # noqa: E402
import reeve.scheduler.runner as runner  # noqa: E402
from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.loop import AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.scheduler.store import JobStore  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


class FakeTelegram:
    """Scripted Bot API over httpx.MockTransport; captures every request."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []
        self.script: list[list[dict]] = []  # one entry per getUpdates call
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8") or "{}")
        with self._lock:
            self.requests.append((method, payload))
            if method == "getUpdates":
                updates = self.script.pop(0) if self.script else []
                return httpx.Response(200, json={"ok": True, "result": updates})
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 100 + len(self.requests)}}
        )

    def texts(self, marker: str | None = None) -> list[str]:
        return [
            payload.get("text", "")
            for method, payload in self.requests
            if method == "sendMessage" and (marker is None or marker in payload.get("text", ""))
        ]


def make_settings(tmp_path, *, token: str = "123:abc", owner: str = "42") -> Settings:
    config = Config()
    config.telegram.owner_id = owner
    # Everything stateful lives in tmp — never in the user's real state dir.
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.memory.path = str(tmp_path / "memory")
    config.server.require_cloud = False  # gateless by test convention
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
        telegram_bot_token=token,
    )


def make_gateway(tmp_path, fake, provider=None, approval_timeout=0.5, settings=None):
    settings = settings or make_settings(tmp_path)
    client = tg.TelegramClient(
        "unused",
        client=httpx.Client(base_url="http://tg.test", transport=httpx.MockTransport(fake.handler)),
    )
    gateway = tg.TelegramGateway(
        settings,
        client=client,
        store=JobStore(tmp_path / "jobs.json"),
        log=lambda line: None,
        approval_timeout=approval_timeout,
    )
    if provider is None:
        provider = FakeProvider([assistant_text("Ответ.")])
    return gateway, provider


def attach_loop(gateway, provider, tmp_path) -> None:
    registry = build_registry()
    gateway._loop = AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=gateway.confirm),
        storage=Storage(tmp_path / "tg.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    gateway._loop_built = True


def owner_message(text, user_id=42, chat_id=42, update_id=1) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10 + update_id,
            "from": {"id": user_id},
            "chat": {"id": chat_id},
            "text": text,
        },
    }


def callback_update(action: str, approval_id: str, user_id=42, update_id=99) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": user_id},
            "data": f"{action}:{approval_id}",
            "message": {"chat": {"id": 42}, "message_id": 101},
        },
    }


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def approval_id_from(fake: FakeTelegram) -> str:
    """Pull the approval id out of the guard's keyboard message."""
    for method, payload in fake.requests:
        if method != "sendMessage":
            continue
        markup = (payload.get("reply_markup") or {}).get("inline_keyboard") or []
        for row in markup:
            for button in row:
                data = button.get("callback_data", "")
                if data.startswith("approve:"):
                    return data.partition(":")[2]
    raise AssertionError("Вопрос стража с кнопками не был отправлен")


def edit_texts(fake: FakeTelegram) -> list[str]:
    """Texts posted via editMessageText (the guard's decision line)."""
    return [
        payload.get("text", "")
        for method, payload in fake.requests
        if method == "editMessageText"
    ]


# ------------------------------------------------------------ owner binding

def test_stranger_is_silently_ignored(tmp_path):
    fake = FakeTelegram()
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._poll_cycle(0)
    gateway._poll_cycle(0)  # idempotent: no updates
    assert fake.texts() == []
    assert provider.calls == []  # the model was never invoked


def test_gateway_requires_token_and_owner(tmp_path):
    with pytest.raises(ValueError, match="REEVE_TELEGRAM_BOT_TOKEN"):
        tg.TelegramGateway(make_settings(tmp_path, token=""))
    with pytest.raises(ValueError, match="owner_id"):
        tg.TelegramGateway(make_settings(tmp_path, owner=""))


# ----------------------------------------------------------------- commands

def test_start_and_status_answered_without_model(tmp_path):
    fake = FakeTelegram()
    fake.script = [[owner_message("/start"), owner_message("/status", update_id=2)]]
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._poll_cycle(0)
    assert any("Reeve на связи" in t for t in fake.texts())
    assert any("Reeve v" in t for t in fake.texts())
    assert provider.calls == []


# ------------------------------------------------------------ dialog turn

def test_owner_message_gets_answer(tmp_path):
    fake = FakeTelegram()
    provider = FakeProvider([assistant_text("Привет, владелец!")])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._spawn(gateway._agent_worker)
    try:
        gateway._inbox.put((42, "привет", None))
        assert gateway._turn_done.wait(5)
        assert fake.texts() == ["Привет, владелец!"]
    finally:
        gateway.close()


def test_provider_error_reported_to_chat(tmp_path):
    from reeve.providers.base import ProviderError

    fake = FakeTelegram()
    provider = FakeProvider([ProviderError("нет сети")])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._spawn(gateway._agent_worker)
    try:
        gateway._inbox.put((42, "вопрос", None))
        assert gateway._turn_done.wait(5)
        assert any("Ошибка провайдера" in t and "нет сети" in t for t in fake.texts())
    finally:
        gateway.close()


# --------------------------------------------------------- guard's buttons

def _ask_outside_write(tmp_path, fake, provider, gateway):
    """Start a turn that needs the owner's confirmation; wait for the question."""
    gateway._spawn(gateway._agent_worker)
    gateway._inbox.put((42, "запиши наружу", None))
    assert wait_for(lambda: any("СТРАЖ" in t for t in fake.texts()))
    return approval_id_from(fake)


def test_guard_buttons_allow(tmp_path):
    outside = tmp_path.parent / "tg_allow.txt"
    fake = FakeTelegram()
    provider = FakeProvider(
        [
            assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c"),
            assistant_text("Готово."),
        ]
    )
    gateway, _ = make_gateway(tmp_path, fake, provider, approval_timeout=10)
    attach_loop(gateway, provider, tmp_path)
    try:
        approval_id = _ask_outside_write(tmp_path, fake, provider, gateway)
        fake.script = [[callback_update("approve", approval_id)]]
        gateway._poll_cycle(0)
        assert gateway._turn_done.wait(5)
        assert outside.exists()
        assert "Готово." in fake.texts()
        assert any("Разрешено" in t for t in edit_texts(fake))
    finally:
        gateway.close()
        outside.unlink(missing_ok=True)


def test_guard_buttons_deny(tmp_path):
    outside = tmp_path.parent / "tg_deny.txt"
    fake = FakeTelegram()
    provider = FakeProvider(
        [
            assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c"),
            assistant_text("Обошёлся без записи."),
        ]
    )
    gateway, _ = make_gateway(tmp_path, fake, provider, approval_timeout=10)
    attach_loop(gateway, provider, tmp_path)
    try:
        approval_id = _ask_outside_write(tmp_path, fake, provider, gateway)
        fake.script = [[callback_update("deny", approval_id)]]
        gateway._poll_cycle(0)
        assert gateway._turn_done.wait(5)
        assert not outside.exists()
        assert "Обошёлся без записи." in fake.texts()
        assert any("Отклонено" in t for t in edit_texts(fake))
    finally:
        gateway.close()


def test_guard_timeout_denies(tmp_path):
    outside = tmp_path.parent / "tg_timeout.txt"
    fake = FakeTelegram()
    provider = FakeProvider(
        [
            assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c"),
            assistant_text("Прошёл без действия."),
        ]
    )
    gateway, _ = make_gateway(tmp_path, fake, provider, approval_timeout=0.2)
    attach_loop(gateway, provider, tmp_path)
    try:
        gateway._spawn(gateway._agent_worker)
        gateway._inbox.put((42, "запиши наружу", None))
        assert wait_for(lambda: any("СТРАЖ" in t for t in fake.texts()))
        # No button press — the wait must expire and mean "no".
        assert gateway._turn_done.wait(5)
        assert not outside.exists()
        assert any("Время вышло" in t for t in edit_texts(fake))
    finally:
        gateway.close()


def test_long_guard_question_goes_out_in_full():
    """A question longer than one message is sent as plain chunks first,
    character for character; the button message points at them."""
    fake = FakeTelegram()
    client = tg.TelegramClient(
        "unused",
        client=httpx.Client(base_url="http://tg.test", transport=httpx.MockTransport(fake.handler)),
    )
    command = "echo 'a\nb'\n" + "x" * 6000
    question = f"команда shell: выполнить: {command}"
    client.ask_owner(42, question, "ap1")
    sent = fake.texts()
    assert "".join(sent[:-1]) == f"СТРАЖ · {question}"
    assert all(len(part) <= tg.TELEGRAM_MESSAGE_LIMIT - 100 for part in sent)
    assert "полный текст выше" in sent[-1]
    keyboard = fake.requests[-1][1].get("reply_markup", {})
    assert "approve:ap1" in json.dumps(keyboard)


# ------------------------------------------------------------- job delivery

def test_job_result_delivered_to_owner(tmp_path, monkeypatch):
    fake = FakeTelegram()
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)

    job = gateway._store.add(name="утро", cron="* * * * *", task="сводка", workdir=tmp_path)
    gateway._store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))

    def fake_build(settings, mode, *, workdir=None, **kwargs):
        registry = build_registry()
        return AgentLoop(
            provider=FakeProvider([assistant_text("Отчёт по расписанию.")]),
            registry=registry,
            gate=ApprovalGate(mode),
            storage=Storage(tmp_path / "job.sqlite3"),
            system_prompt=build_system_prompt(tmp_path, registry),
            workdir=workdir or tmp_path,
        )

    monkeypatch.setattr(runner, "build_loop", fake_build)
    gateway._spawn(gateway._job_worker)
    try:
        assert gateway._jobs_done.wait(5)
        delivery = [t for t in fake.texts() if "⏰" in t]
        assert len(delivery) == 1
        assert "утро" in delivery[0]
        assert "Отчёт по расписанию." in delivery[0]
    finally:
        gateway.close()


# -------------------------------------------------- pending write review

def button_data(fake: FakeTelegram, prefix: str) -> list[str]:
    """All callback_data values with the given prefix, in send order."""
    found = []
    for method, payload in fake.requests:
        if method != "sendMessage":
            continue
        for row in (payload.get("reply_markup") or {}).get("inline_keyboard") or []:
            for button in row:
                data = button.get("callback_data", "")
                if data.startswith(prefix + ":"):
                    found.append(data.partition(":")[2])
    return found


def test_pending_overview_empty(tmp_path):
    fake = FakeTelegram()
    fake.script = [[owner_message("/pending")]]
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._poll_cycle(0)
    assert fake.texts() == ["Отложенных записей памяти нет."]


def test_pending_review_allow(tmp_path):
    fake = FakeTelegram()
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    staged = gateway._pending_store.stage("memory", "новый факт", mode="scheduled")

    fake.script = [[owner_message("/pending")]]
    gateway._poll_cycle(0)
    assert any("Отложенная запись" in t for t in fake.texts())
    assert "новый факт" in "\n".join(fake.texts())
    assert button_data(fake, "mem-yes") == [staged.id]

    fake.script = [[callback_update("mem-yes", staged.id, update_id=7)]]
    gateway._poll_cycle(1)
    memory_file = tmp_path / "memory" / "MEMORY.md"
    assert memory_file.read_text(encoding="utf-8") == "новый факт"
    assert any("Принято" in t for t in edit_texts(fake))
    assert gateway._pending_store.list() == []


def test_pending_review_deny(tmp_path):
    fake = FakeTelegram()
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    staged = gateway._pending_store.stage("user", "не пропускать", mode="oneshot")

    fake.script = [[owner_message("/pending"), callback_update("mem-no", staged.id, update_id=7)]]
    gateway._poll_cycle(0)
    assert gateway._pending_store.list() == []
    assert any("Отклонено" in t for t in edit_texts(fake))
    assert not (tmp_path / "memory" / "USER.md").exists()


def test_status_counts_pending_writes(tmp_path):
    fake = FakeTelegram()
    fake.script = [[owner_message("/status")]]
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._pending_store.stage("memory", "факт", mode="scheduled")
    gateway._poll_cycle(0)
    assert any("отложенных записей: 1" in t for t in fake.texts())


# ---------------------------------------------------------------- transport

def make_raw_client(handler) -> tg.TelegramClient:
    return tg.TelegramClient(
        "unused",
        client=httpx.Client(base_url="http://tg.test", transport=httpx.MockTransport(handler)),
    )


def test_api_error_on_ok_false():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )

    client = make_raw_client(handler)
    with pytest.raises(tg.TelegramAPIError, match="Bad Request"):
        client.send_message(1, "текст")


def test_network_error_wrapped():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("сеть лежит")

    client = make_raw_client(handler)
    with pytest.raises(tg.TelegramAPIError, match="сеть лежит"):
        client.send_message(1, "текст")


def test_get_updates_sends_offset_and_allowed_updates():
    store: dict = {}

    def capture(request: httpx.Request) -> httpx.Response:
        store.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": 7}]})

    client = make_raw_client(capture)
    updates = client.get_updates(5, 30)
    assert updates == [{"update_id": 7}]
    assert store["offset"] == 5
    assert store["timeout"] == 30
    assert store["allowed_updates"] == ["message", "callback_query"]


def test_send_message_chunks_long_text():
    fake = FakeTelegram()
    client = tg.TelegramClient(
        "unused",
        client=httpx.Client(base_url="http://tg.test", transport=httpx.MockTransport(fake.handler)),
    )
    client.send_message(1, "строка\n" * 1500)  # ~12 000 chars
    sends = [payload for method, payload in fake.requests if method == "sendMessage"]
    assert len(sends) >= 3
    assert all(len(payload["text"]) <= tg.TELEGRAM_MESSAGE_LIMIT for payload in sends)
    assert "".join(p["text"] for p in sends).count("строка") == 1500


def test_chunks_prefer_line_boundaries():
    text = "\n".join(f"строка-{i}" for i in range(1000))
    parts = tg._chunks(text, 200)
    assert all(len(part) <= 200 for part in parts)
    assert "\n".join(parts) == text


# ------------------------------------------------------------- ask_owner

def _wait_asks(gateway):
    for _ in range(100):
        if gateway._asks:
            (key,) = gateway._asks.keys()
            return key
        time.sleep(0.02)
    raise AssertionError("вопрос не появился")


def test_ask_owner_choice_button_flow(tmp_path):
    fake = FakeTelegram()
    gateway, _ = make_gateway(tmp_path, fake, approval_timeout=2.0)
    gateway._current_chat_id = 42
    answers: dict[str, str | None] = {}

    def ask() -> None:
        answers["result"] = gateway._ask("Какой банк ведём?", ["Сбер", "Тинькофф"])

    thread = threading.Thread(target=ask)
    thread.start()
    key = _wait_asks(gateway)
    for _ in range(20):
        if any("ВОПРОС" in text for text in fake.texts()):
            break
        time.sleep(0.05)  # клавиатура в полёте к фейку — ждём её
    assert any("ВОПРОС" in text for text in fake.texts())
    gateway._handle_ask_callback({"id": "cb"}, f"{key}:1")  # second choice
    thread.join(3)
    assert answers["result"] == "Тинькофф"
    assert gateway._asks == {}  # box cleaned up


def test_ask_owner_free_text_flow(tmp_path):
    fake = FakeTelegram()
    gateway, _ = make_gateway(tmp_path, fake, approval_timeout=2.0)
    gateway._current_chat_id = 42
    answers: dict[str, str | None] = {}

    def ask() -> None:
        answers["result"] = gateway._ask("Формат письма?", [])

    thread = threading.Thread(target=ask)
    thread.start()
    key = _wait_asks(gateway)
    gateway._handle_ask_callback({"id": "cb"}, f"{key}:free")  # «Свой ответ»
    # The next owner message is the answer, not a new turn.
    gateway._handle_message({"from": {"id": "42"}, "chat": {"id": 42}, "text": "коротко, три абзаца"})
    thread.join(3)
    assert answers["result"] == "коротко, три абзаца"


def test_ask_owner_timeout_returns_none(tmp_path):
    fake = FakeTelegram()
    gateway, _ = make_gateway(tmp_path, fake, approval_timeout=0.3)
    gateway._current_chat_id = 42
    assert gateway._ask("Успеваем?", ["Да", "Нет"]) is None


def test_job_result_carries_the_turn_diagnostics(tmp_path):
    """A completed job with turn diagnostics (an injection scan finding) tells
    the owner even when the model stayed silent."""
    from types import SimpleNamespace

    fake = FakeTelegram()
    gateway, _ = make_gateway(tmp_path, fake)
    job = SimpleNamespace(name="утро")
    result = SimpleNamespace(
        completed=True,
        final_text="Сводка готова.",
        error=None,
        exit_reason="final_text",
        diagnostics=["prompt-инъекция в результате «web_fetch»: injection_ignore"],
    )
    gateway._notify_job(job, result)
    texts = fake.texts()
    assert any("Сводка готова." in t and "Примечания хода" in t for t in texts)
    assert any("prompt-инъекция" in t for t in texts)

    clean = SimpleNamespace(
        completed=True, final_text="Сводка готова.", error=None,
        exit_reason="final_text", diagnostics=[],
    )
    gateway._notify_job(job, clean)
    texts = fake.texts()
    assert any("Сводка готова." in t and "Примечания хода" not in t for t in texts)
