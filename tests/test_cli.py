"""CLI tests (typer): run -z with the report, doctor without keys, chat.

No network is used: make_provider is substituted with a fake provider,
and the configuration files live in a temporary folder.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.cli as cli  # noqa: E402
import reeve.runtime as runtime  # noqa: E402
from reeve.providers.base import ProviderError  # noqa: E402

runner = CliRunner()


def all_output(result) -> str:
    """stdout+stderr together, regardless of the CliRunner version."""
    try:
        stderr = result.stderr or ""
    except Exception:  # noqa: BLE001 — в старых версиях stderr недоступен
        stderr = ""
    return result.output + stderr


@pytest.fixture
def configured(tmp_path, monkeypatch):
    """A folder with config.toml + .env; environment variables are clean."""
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        '[provider]\nname = "test"\n[agent]\niterations_limit = 3\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=test-key\n"
        "REEVE_BASE_URL=https://api.test/v1\n"
        "REEVE_MODEL=fake-model\n",
        encoding="utf-8",
    )
    # Storage goes to the temp folder, not the user's ~/.local/state.
    (tmp_path / "config.toml").write_text(
        '[provider]\nname = "test"\n[agent]\niterations_limit = 3\n'
        f'[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    return tmp_path


def patch_provider(monkeypatch, provider):
    # The provider factory lives in reeve.runtime — that is the single patch point.
    monkeypatch.setattr(runtime, "make_provider", lambda settings, model=None: provider)


# ------------------------------------------------------------------ run

def test_run_answers_and_writes_usage_file(configured, monkeypatch):
    patch_provider(monkeypatch, FakeProvider([assistant_text("Ответ готов.")]))
    usage_path = configured / "usage.json"
    result = runner.invoke(cli.app, ["run", "-z", "привет", "--usage-file", str(usage_path)])
    assert result.exit_code == 0, result.output
    assert "Ответ готов." in result.output
    report = json.loads(usage_path.read_text(encoding="utf-8"))
    assert report["completed"] is True
    assert report["model"] == "fake-model"
    assert report["provider"] == "fake"
    assert report["input_tokens"] == 10
    assert report["total_tokens"] == 15
    assert report["api_calls"] == 1
    assert report["turn_exit_reason"] == "final_text"


def test_run_denies_outside_write_but_succeeds(configured, monkeypatch):
    patch_provider(
        monkeypatch,
        FakeProvider(
            [
                assistant_tool("write_file", {"path": "/etc/reeve-запрет", "content": "x"}),
                assistant_text("Не могу записывать вне рабочей папки."),
            ]
        ),
    )
    result = runner.invoke(cli.app, ["run", "-z", "попытка"])
    assert result.exit_code == 0
    assert "Не могу" in result.output
    assert not Path("/etc/reeve-запрет").exists()


def test_run_provider_error_exit_code(configured, monkeypatch):
    patch_provider(monkeypatch, FakeProvider([ProviderError("нет сети")]))
    result = runner.invoke(cli.app, ["run", "-z", "вопрос"])
    assert result.exit_code == 1
    assert "нет сети" in all_output(result)


def test_run_iteration_limit_exit_code(configured, monkeypatch):
    # iterations_limit = 3 comes from the fixture's config.toml.
    patch_provider(monkeypatch, FakeProvider([assistant_tool("list_files", {})], repeat_last=True))
    result = runner.invoke(cli.app, ["run", "-z", "бесконечность"])
    assert result.exit_code == 1
    assert "лимит итераций" in all_output(result)


# --------------------------------------------------------------- doctor

def test_doctor_without_env_fails_with_hints(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 2
    assert "REEVE_API_KEY" in result.output
    assert "Связь с провайдером" in result.output


def test_doctor_ok_with_fake_transport(configured, monkeypatch):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    transport = httpx.MockTransport(handler)

    def make(settings, model=None):
        from reeve.providers.openai_compat import OpenAICompatProvider

        return OpenAICompatProvider(
            base_url=settings.base_url,
            api_key=settings.api_key,
            model=settings.model,
            provider_name=settings.config.provider.name,
            transport=transport,
        )

    monkeypatch.setattr(runtime, "make_provider", make)
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "Связь с провайдером" in result.output
    assert "test-key" not in result.output  # ключ не показывается целиком


# ------------------------------------------------------------- selfcheck

def test_selfcheck_offline_is_green(configured):
    result = runner.invoke(cli.app, ["selfcheck", "--offline"])
    assert result.exit_code == 0, result.output
    assert "Хранилище" in result.output
    assert "Страж (безлюдный отказ)" in result.output
    assert "Аудитор скриптов" in result.output
    assert "пропущено" in result.output


def test_selfcheck_live_with_fake_transport(configured, monkeypatch):
    """Ping, plain completion and stream all pass against one mock endpoint."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        payload = json.loads(request.content)
        if payload.get("stream"):
            events = [
                {"choices": [{"delta": {"content": "6"}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}},
            ]
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
            return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "Четыре"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
            },
        )

    transport = httpx.MockTransport(handler)

    def make(settings, model=None):
        from reeve.providers.openai_compat import OpenAICompatProvider

        return OpenAICompatProvider(
            base_url=settings.base_url,
            api_key=settings.api_key,
            model=settings.model,
            provider_name=settings.config.provider.name,
            transport=transport,
        )

    monkeypatch.setattr(runtime, "make_provider", make)
    result = runner.invoke(cli.app, ["selfcheck"])
    assert result.exit_code == 0, result.output
    assert "Четыре" in result.output
    assert "Стрим" in result.output


# ----------------------------------------------------------------- chat

def test_chat_exit_immediately(configured, monkeypatch):
    result = runner.invoke(cli.app, ["chat"], input="/exit\n")
    assert result.exit_code == 0
    assert "вы ›" in result.output


def _seed_session(configured, *, mode: str = "interactive") -> str:
    from reeve.config import load_settings
    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage

    settings = load_settings(None, None)
    storage = Storage(settings.resolve_storage_path())
    sid = storage.create_session(mode=mode, workdir=str(configured), model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="системный промпт"))
    storage.add_message(sid, ChatMessage(role="user", content="что по НДС?"))
    storage.add_message(sid, ChatMessage(role="assistant", content="Порог — 20 млн."))
    storage.close()
    return sid


def test_chat_continue_adopts_last_session(configured, monkeypatch):
    _seed_session(configured)
    provider = FakeProvider([assistant_text("продолжаем")])
    patch_provider(monkeypatch, provider)
    result = runner.invoke(cli.app, ["chat", "--continue"], input="и что дальше?\n/exit\n")
    assert result.exit_code == 0, all_output(result)
    assert "Продолжаю сессию" in result.output
    # The old dialogue really rides along in the resumed transcript.
    contents = [message.content for message in provider.last_messages]
    assert "что по НДС?" in contents
    assert "Порог — 20 млн." in contents


def test_chat_continue_without_history_starts_fresh(configured, monkeypatch):
    patch_provider(monkeypatch, FakeProvider([assistant_text("ответ")]))
    result = runner.invoke(cli.app, ["chat", "--continue"], input="/exit\n")
    assert result.exit_code == 0, all_output(result)
    assert "Прошлых диалогов нет" in all_output(result)


def test_chat_session_unknown_id_fails(configured):
    result = runner.invoke(cli.app, ["chat", "--session", "нет-такого"], input="/exit\n")
    assert result.exit_code == 2
    assert "не найдена" in all_output(result)


def test_chat_ignores_scheduled_sessions_when_continuing(configured, monkeypatch):
    _seed_session(configured, mode="scheduled")
    patch_provider(monkeypatch, FakeProvider([assistant_text("ответ")]))
    result = runner.invoke(cli.app, ["chat", "--continue"], input="/exit\n")
    assert result.exit_code == 0, all_output(result)
    assert "Прошлых диалогов нет" in all_output(result)


# ------------------------------------------------------------- pending

def _pending_store_for(configured, monkeypatch):
    """A PendingStore bound to the fixture's tmp paths (state under tmp)."""
    from reeve.config import load_settings
    from reeve.pending import PendingStore
    from reeve.runtime import resolve_pending_dir

    monkeypatch.setenv("XDG_STATE_HOME", str(configured / "xdg"))
    settings = load_settings(None, None)
    return PendingStore(settings.resolve_memory_dir(), base=resolve_pending_dir(settings)), settings


def test_pending_cli_roundtrip(configured, monkeypatch):
    store, settings = _pending_store_for(configured, monkeypatch)
    write = store.stage("memory", "факт о проекте", mode="scheduled")

    result = runner.invoke(cli.app, ["pending", "list"])
    assert result.exit_code == 0, all_output(result)
    assert write.id in result.output

    result = runner.invoke(cli.app, ["pending", "show", write.id])
    assert result.exit_code == 0
    assert "новый файл" in result.output
    assert "факт о проекте" in result.output

    result = runner.invoke(cli.app, ["pending", "approve", write.id])
    assert result.exit_code == 0, all_output(result)
    assert "Принято" in result.output
    memory_file = settings.resolve_memory_dir() / "MEMORY.md"
    assert memory_file.read_text(encoding="utf-8") == "факт о проекте"

    write2 = store.stage("user", "черновик профиля", mode="oneshot")
    result = runner.invoke(cli.app, ["pending", "deny", write2.id])
    assert "Отклонено" in result.output
    assert not (settings.resolve_memory_dir() / "USER.md").exists()

    result = runner.invoke(cli.app, ["pending", "list"])
    assert "Отложенных записей нет" in result.output


def test_pending_cli_unknown_id(configured, monkeypatch):
    _pending_store_for(configured, monkeypatch)
    result = runner.invoke(cli.app, ["pending", "approve", "nope"])
    assert result.exit_code == 2
    assert "не найдена" in all_output(result)


# ------------------------------------------------------------- telegram

def test_telegram_requires_token_and_owner(configured, monkeypatch):
    """The fixture's .env has no bot token and config.toml has no owner_id —
    the command must refuse to start with actionable hints (exit code 2)."""
    result = runner.invoke(cli.app, ["telegram"])
    assert result.exit_code == 2
    out = all_output(result)
    assert "REEVE_TELEGRAM_BOT_TOKEN" in out
    assert "owner_id" in out


def test_telegram_daemon_answers_start_and_stops(configured, monkeypatch):
    """With token + owner configured and a mocked Bot API, the daemon starts,
    answers /start and shuts down cleanly after one poll cycle."""
    import json as json_module

    import httpx

    import reeve.gateways.telegram as tg
    from reeve.scheduler.store import JobStore

    env = configured / ".env"
    env.write_text(
        env.read_text(encoding="utf-8") + "REEVE_TELEGRAM_BOT_TOKEN=123:abc\n",
        encoding="utf-8",
    )
    config = configured / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8") + '[telegram]\nowner_id = "42"\n',
        encoding="utf-8",
    )
    patch_provider(monkeypatch, FakeProvider([assistant_text("Ответ.")]))

    requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json_module.loads(request.content.decode("utf-8") or "{}")
        requests.append((method, payload))
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": [
                {"update_id": 1, "message": {
                    "message_id": 1, "from": {"id": 42}, "chat": {"id": 42},
                    "text": "/start"}},
            ]})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    class OneCycleGateway(tg.TelegramGateway):
        """Test daemon: stops itself after the first poll cycle."""

        def _poll_cycle(self, offset: int) -> int:
            new_offset = super()._poll_cycle(offset)
            self._stopped.set()
            return new_offset

    def build(settings, **kwargs):
        client = tg.TelegramClient(
            "unused",
            client=httpx.Client(
                base_url="http://tg.test", transport=httpx.MockTransport(handler)
            ),
        )
        return OneCycleGateway(
            settings,
            client=client,
            store=JobStore(configured / "jobs.json"),
            log=lambda line: None,
        )

    monkeypatch.setattr(tg, "TelegramGateway", build)
    result = runner.invoke(cli.app, ["telegram"])
    assert result.exit_code == 0, all_output(result)
    sent = [payload.get("text", "") for method, payload in requests if method == "sendMessage"]
    assert any("Reeve на связи" in t for t in sent)


def test_chat_single_turn(configured, monkeypatch):
    patch_provider(monkeypatch, FakeProvider([assistant_text("Привет, владелец!")]))
    result = runner.invoke(cli.app, ["chat"], input="здравствуй\n/exit\n")
    assert result.exit_code == 0
    assert "Привет, владелец!" in result.output
    assert "токены" in result.output  # расход показан после хода


def test_chat_denied_action_in_oneshot_style_is_asked(configured, monkeypatch):
    """In interactive mode the guard asks: "no" → the action is not performed."""
    outside = configured.parent / "chat-вне.txt"
    patch_provider(
        monkeypatch,
        FakeProvider(
            [
                assistant_tool("write_file", {"path": str(outside), "content": "x"}),
                assistant_text("Понял, не буду."),
            ]
        ),
    )
    result = runner.invoke(cli.app, ["chat"], input="запиши наружу\n/exit\n")
    assert result.exit_code == 0
    assert not outside.exists()
    assert "СТРАЖ" in result.output
    assert "Разрешить действие?" in result.output


def test_chat_guard_question_is_verbatim(configured, monkeypatch):
    """A "[word]" fragment in the action text survives the prompt: rich
    markup must not swallow what the owner is asked to approve."""
    outside = configured.parent / "chat-[a-z].txt"
    patch_provider(
        monkeypatch,
        FakeProvider(
            [
                assistant_tool("write_file", {"path": str(outside), "content": "x"}),
                assistant_text("Понял, не буду."),
            ]
        ),
    )
    result = runner.invoke(cli.app, ["chat"], input="запиши наружу\nn\n/exit\n")
    assert result.exit_code == 0
    assert not outside.exists()
    assert "chat-[a-z].txt" in result.output


def test_doctor_missing_explicit_config_exits_2(tmp_path):
    result = runner.invoke(cli.app, ["doctor", "--config", str(tmp_path / "нет-такого.toml")])
    assert result.exit_code == 2
    assert "не найден" in all_output(result)


def test_run_writes_usage_file_into_new_dir(configured, monkeypatch):
    patch_provider(monkeypatch, FakeProvider([assistant_text("Ответ.")]))
    usage_path = configured / "вложенно" / "usage.json"
    result = runner.invoke(cli.app, ["run", "-z", "привет", "--usage-file", str(usage_path)])
    assert result.exit_code == 0
    assert usage_path.is_file()


def test_history_finds_past_messages(configured):
    from reeve.providers.base import ChatMessage
    from reeve.storage import Storage

    storage = Storage(configured / "reeve.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(configured), model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="договор с поставщиком хлеба"))
    result = runner.invoke(cli.app, ["history", "договор"])
    assert result.exit_code == 0, result.output
    assert "договор" in result.output
    assert sid[:8] in result.output
    result = runner.invoke(cli.app, ["history", "носорог"])
    assert result.exit_code == 0 and "Совпадений нет" in result.output


def test_doctor_reports_integrity_of_what_holds_the_data(configured, monkeypatch):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(
        runtime,
        "make_provider",
        lambda s, model=None: runtime.OpenAICompatProvider(
            base_url=s.base_url, api_key=s.api_key, model=s.model,
            provider_name=s.config.provider.name, transport=httpx.MockTransport(handler),
        ),
    )
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "Хранилище (SQLite)" in result.output and "quick_check ok" in result.output
    assert "ещё не делалась" in result.output  # no backup yet — the doctor says so
    assert "Чекпоинты" in result.output
    assert "Задания" in result.output


def test_doctor_sees_a_backup_once_it_exists(configured, monkeypatch):
    import httpx

    from reeve.backup import create_backup

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(
        runtime,
        "make_provider",
        lambda s, model=None: runtime.OpenAICompatProvider(
            base_url=s.base_url, api_key=s.api_key, model=s.model,
            provider_name=s.config.provider.name, transport=httpx.MockTransport(handler),
        ),
    )
    from reeve.config import load_settings

    settings = load_settings(None, None)
    create_backup(settings)
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "свежая" in result.output


def test_a_corrupt_backup_inside_is_named_by_doctor(configured, monkeypatch):
    import httpx
    import zipfile

    from reeve.backup import backup_dest_dir
    from reeve.config import load_settings

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(
        runtime,
        "make_provider",
        lambda s, model=None: runtime.OpenAICompatProvider(
            base_url=s.base_url, api_key=s.api_key, model=s.model,
            provider_name=s.config.provider.name, transport=httpx.MockTransport(handler),
        ),
    )
    dest = backup_dest_dir(load_settings(None, None))
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest / "reeve-backup-20260101-000000.zip", "w") as zf:
        zf.writestr("reeve.sqlite3", "это не база, а просто текст")
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code != 0  # a copy that would fail at restore time is a failure
    assert "база внутри повреждена" in result.output


def test_approvals_test_reads_arguments_like_a_real_turn(configured):
    """An unknown key or an unreadable value never reaches the guard in real
    turns — the dry-run says so instead of showing a verdict."""
    result = runner.invoke(cli.app, ["approvals", "test", "--tool", "write_file",
                                     "--args", '{"path": "a.txt", "mode": "append"}'])
    assert result.exit_code == 3
    assert "нет аргумента" in result.output
    assert "правьте --args" in result.output
    # A coerced value reads fine: the verdict is the normal one.
    ok = runner.invoke(cli.app, ["approvals", "test", "--tool", "edit_file",
                                 "--args", '{"path": "a.txt", "old_string": "x", "new_string": "y", "replace_all": "false"}'])
    assert ok.exit_code in (0, 2)
    assert "Ошибка" not in ok.output


def test_jobs_run_prints_turn_diagnostics(configured, monkeypatch):
    from reeve.core.loop import LoopResult
    from reeve.scheduler.store import JobStore

    # jobs run resolves the store through [scheduler].path — pin it to the fixture folder.
    (configured / "config.toml").write_text(
        '[provider]\nname = "test"\n[storage]\n'
        f'path = "{configured / "reeve.sqlite3"}"\n'
        f'[scheduler]\npath = "{configured / "jobs.json"}"\n',
        encoding="utf-8",
    )
    store = JobStore(configured / "jobs.json")
    store.add(name="утро", cron="* * * * *", task="т", workdir=configured)
    monkeypatch.setattr(
        cli, "run_job",
        lambda job, settings: LoopResult(
            final_text="Готово.", completed=True, exit_reason="final_text",
            diagnostics=["лимит провайдера почти исчерпан: осталось 4 из 100 запросов"],
        ),
    )
    result = runner.invoke(cli.app, ["jobs", "run", "утро"])
    assert result.exit_code == 0, result.output
    assert "Готово." in result.output
    assert "лимит провайдера почти исчерпан" in result.output
