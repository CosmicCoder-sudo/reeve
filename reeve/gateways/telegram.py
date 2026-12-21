"""Telegram gateway: the owner talks to the agent from their messenger.

One core, one more entry point. The bot obeys exactly one person — the
owner bound by numeric id in config.toml; strangers' messages are
silently ignored, nothing about the agent leaks to them. Risky actions
are confirmed with inline buttons right in the chat: the guard's question
becomes a message with «Разрешить/Запретить», the agent thread waits for
the press (or the timeout — silence means «no»). Due scheduled jobs run
in a side thread and their results are delivered to the owner's chat, so
`reeve telegram` is a complete M2 daemon: dialog + schedule in one.

Transport is the plain Telegram Bot API over long polling — no bot
frameworks, just httpx, same as everywhere else in reeve.
"""

from __future__ import annotations

import queue
import threading
import uuid
from typing import Any, Callable

import httpx

from reeve import __version__
from reeve.approval import Mode
from reeve.config import Settings
from reeve.core.loop import (
    EXIT_FINAL_TEXT,
    EXIT_ITERATIONS_LIMIT,
    EXIT_PROVIDER_ERROR,
    AgentLoop,
)
from reeve.pending import PendingError, PendingStore
from reeve.runtime import build_loop, resolve_pending_dir
from reeve.scheduler.runner import run_due
from reeve.scheduler.store import JobStore

TELEGRAM_MESSAGE_LIMIT = 4096
# Long polling needs an HTTP read timeout strictly above the server-side wait.
_POLL_TIMEOUT_HEADROOM = 10.0


class TelegramAPIError(RuntimeError):
    """Telegram Bot API answered with ok=false or the request failed."""


class TelegramClient:
    """Thin Telegram Bot API client over httpx (no bot frameworks).

    Tests inject their own httpx.Client with a MockTransport — the class
    itself never touches the network in the test suite.
    """

    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        poll_timeout_seconds: int = 30,
    ) -> None:
        self._token = token
        self._client = client or httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}",
            timeout=httpx.Timeout(poll_timeout_seconds + _POLL_TIMEOUT_HEADROOM),
        )

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            response = self._client.post(f"/{method}", json=payload)
        except httpx.HTTPError as exc:
            raise TelegramAPIError(f"{method}: {exc}") from exc
        data = response.json() if response.status_code == 200 else {}
        if not data.get("ok"):
            description = data.get("description") or f"HTTP {response.status_code}"
            raise TelegramAPIError(f"{method}: {description}")
        return data.get("result") or {}

    # ------------------------------------------------------------- API calls

    def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]:
        """Long polling: new updates (or an empty list after the wait)."""
        result = self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        return list(result)

    def send_message(self, chat_id: int, text: str) -> dict[str, Any]:
        """Send text, splitting it into Telegram-sized chunks."""
        last: dict[str, Any] = {}
        for chunk in _chunks(text, TELEGRAM_MESSAGE_LIMIT - 100):
            last = self._call("sendMessage", {"chat_id": chat_id, "text": chunk})
        return last

    def send_keyboard(
        self,
        chat_id: int,
        text: str,
        buttons: list[list[tuple[str, str]]],
    ) -> dict[str, Any]:
        """A message with an inline keyboard: rows of (label, callback_data)."""
        keyboard = {
            "inline_keyboard": [
                [{"text": label, "callback_data": data} for label, data in row]
                for row in buttons
            ]
        }
        return self._call(
            "sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": keyboard}
        )

    def ask_owner(self, chat_id: int, question: str, approval_id: str) -> dict[str, Any]:
        """The guard's question with «Разрешить/Запретить» buttons."""
        return self.send_keyboard(
            chat_id,
            f"СТРАЖ · {question}",
            [
                [
                    ("✅ Разрешить", f"approve:{approval_id}"),
                    ("⛔ Запретить", f"deny:{approval_id}"),
                ]
            ],
        )

    def ask_question(
        self, chat_id: int, question: str, ask_id: str, choices: list[str]
    ) -> dict[str, Any]:
        """The agent's clarify question: one button per choice + free text."""
        rows = [[(f"· {choice}", f"ask:{ask_id}:{index}")] for index, choice in enumerate(choices)]
        rows.append([("✍️ Свой ответ", f"ask:{ask_id}:free")])
        return self.send_keyboard(chat_id, f"ВОПРОС · {question}", rows)

    def answer_callback(self, callback_query_id: str, text: str | None = None) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        self._call("answerCallbackQuery", payload)

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        self._call(
            "editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text}
        )

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        try:
            self._call("sendChatAction", {"chat_id": chat_id, "action": action})
        except TelegramAPIError:
            pass  # a cosmetic signal — never worth failing a turn over


def _chunks(text: str, size: int) -> list[str]:
    """Split long text into chunks, preferring line boundaries."""
    if len(text) <= size:
        return [text] if text else []
    parts: list[str] = []
    rest = text
    while rest:
        if len(rest) <= size:
            parts.append(rest)
            break
        cut = rest.rfind("\n", 0, size)
        if cut <= 0:
            cut = size
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    return parts


class TelegramGateway:
    """Wires Telegram to the core: owner binding, button approvals, jobs.

    Three threads: the poller (getUpdates long polling), the agent worker
    (owner messages, one turn at a time — the session stays serialized)
    and the job worker (due scheduled jobs, results back to the chat).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client: TelegramClient | None = None,
        loop: AgentLoop | None = None,
        store: JobStore | None = None,
        pending: PendingStore | None = None,
        log: Callable[[str], None] | None = None,
        approval_timeout: float | None = None,
    ) -> None:
        cfg = settings.config.telegram
        owner = cfg.owner_id.strip()
        if not settings.telegram_bot_token:
            raise ValueError(
                "Не задан REEVE_TELEGRAM_BOT_TOKEN — добавьте токен бота в .env"
            )
        if not owner or not owner.isdigit():
            raise ValueError(
                "Не задан telegram.owner_id в config.toml — числовой id владельца в Telegram"
            )
        self._settings = settings
        self._owner_id = owner
        self._client = client or TelegramClient(
            settings.telegram_bot_token,
            poll_timeout_seconds=cfg.poll_timeout_seconds,
        )
        self._store = store or JobStore(settings.config.scheduler.path or None)
        # Staged memory writes from unattended jobs — the owner reviews them
        # right here, with buttons.
        self._pending_store = pending or PendingStore(
            settings.resolve_memory_dir(), base=resolve_pending_dir(settings)
        )
        self._log = log or (lambda line: None)
        self._approval_timeout = (
            approval_timeout
            if approval_timeout is not None
            else float(cfg.approval_timeout_seconds)
        )
        # The loop is built lazily so tests can inject a fake one.
        self._loop = loop
        self._loop_built = loop is not None

        self._stopped = threading.Event()
        self._inbox: queue.Queue[tuple[int, str]] = queue.Queue()
        self._confirmations: dict[str, tuple[threading.Event, dict[str, bool]]] = {}
        # Pending clarify questions (ask_owner): ask_id → (event, box).
        self._asks: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        # Chat of the message being processed — the guard asks there.
        self._current_chat_id: int | None = None
        # Test hooks: turn completion and job tick completion.
        self._turn_done = threading.Event()
        self._jobs_done = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---------------------------------------------------------------- public

    @property
    def confirm(self) -> Callable[[str], bool]:
        """The guard's confirmation callback (buttons in the owner's chat)."""
        return self._confirm

    def run(self) -> None:
        """Blocking daemon: poller in the caller's thread, workers aside."""
        self._spawn(self._agent_worker)
        self._spawn(self._job_worker)
        offset = 0
        while not self._stopped.is_set():
            try:
                offset = self._poll_cycle(offset)
            except TelegramAPIError as exc:
                self._log(f"⚠ Telegram API: {exc} — повторю через 2 с")
                if self._stopped.wait(2.0):
                    break

    def _poll_cycle(self, offset: int) -> int:
        """One getUpdates round + update handling; returns the next offset.

        Raises TelegramAPIError (the daemon retries; tests may let it fly).
        """
        updates = self._client.get_updates(
            offset, self._settings.config.telegram.poll_timeout_seconds
        )
        for update in updates:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            self._handle(update)
        return offset

    def close(self) -> None:
        self._stopped.set()
        self._client.close()

    # ------------------------------------------------------- update handling

    def _handle(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
        elif "message" in update:
            self._handle_message(update["message"])

    def _handle_message(self, message: dict[str, Any]) -> None:
        sender_id = str((message.get("from") or {}).get("id", ""))
        text = message.get("text") or ""
        chat_id = int((message.get("chat") or {}).get("id", 0))
        if sender_id != self._owner_id:
            # A stranger: silence — the bot does not even admit it exists.
            self._log(f"— сообщение от постороннего (id {sender_id or '?'}) проигнорировано")
            return
        if not text:
            self._log("— от владельца пришло не текстовое сообщение, пропускаю")
            return
        if text.startswith("/start"):
            self._send(
                chat_id,
                "Reeve на связи. Просто пишите — отвечу. Опасные действия "
                "спрошу кнопками прямо здесь.",
            )
            return
        if text.startswith("/status"):
            self._send(chat_id, self._status_text())
            return
        if text.startswith("/pending"):
            self._send_pending_overview(chat_id)
            return
        # A pending clarify question waiting for free text: this message is
        # the answer, not a new turn.
        for _ask_id, (event, box) in list(self._asks.items()):
            if box.get("await_text"):
                box["answer"] = text
                box["await_text"] = False
                event.set()
                return
        self._inbox.put((chat_id, text))

    def _handle_callback(self, callback: dict[str, Any]) -> None:
        sender_id = str((callback.get("from") or {}).get("id", ""))
        data = callback.get("data") or ""
        action, _, target_id = data.partition(":")
        if sender_id != self._owner_id:
            try:
                self._client.answer_callback(callback.get("id", ""), "Только для владельца")
            except TelegramAPIError:
                pass
            return
        if action in ("mem-yes", "mem-no"):
            # Review of a staged memory write — decided right in the poll thread.
            self._handle_pending_decision(
                callback.get("message") or {}, action, target_id, callback.get("id", "")
            )
            return
        if action == "ask":
            self._handle_ask_callback(callback, target_id)
            return
        confirmation = self._confirmations.get(target_id)
        if confirmation is not None:
            event, box = confirmation
            box["approved"] = action == "approve"
            event.set()
        try:
            self._client.answer_callback(callback.get("id", ""))
        except TelegramAPIError:
            pass

    # ---------------------------------------------------------- ask_owner

    def _ask(self, question: str, choices: list[str]) -> str | None:
        """Clarify callback: buttons per choice, «Свой ответ» for free text.

        Silence at the timeout means no answer — the tool reports that
        honestly and the model decides on its own.
        """
        chat_id = self._current_chat_id
        if chat_id is None:
            return None
        ask_id = uuid.uuid4().hex[:8]
        event = threading.Event()
        box: dict[str, Any] = {"answer": None, "choices": list(choices), "await_text": False}
        self._asks[ask_id] = (event, box)
        try:
            self._client.ask_question(chat_id, question, ask_id, choices)
        except TelegramAPIError as exc:
            self._asks.pop(ask_id, None)
            self._log(f"⚠ Не удалось задать вопрос владельцу: {exc}")
            return None
        answered = event.wait(self._approval_timeout)
        self._asks.pop(ask_id, None)
        return box["answer"] if answered else None

    def _handle_ask_callback(self, callback: dict[str, Any], target_id: str) -> None:
        """`ask:<ask_id>:<index|free>` — a choice press or the free-text hint."""
        ask_id, _, param = target_id.partition(":")
        record = self._asks.get(ask_id)
        callback_id = callback.get("id", "")
        if record is None:
            try:
                self._client.answer_callback(callback_id)
            except TelegramAPIError:
                pass
            return
        event, box = record
        if param == "free":
            box["await_text"] = True
            try:
                self._client.answer_callback(callback_id, "Напишите ответ следующим сообщением")
            except TelegramAPIError:
                pass
            return
        try:
            index = int(param)
        except ValueError:
            index = -1
        if 0 <= index < len(box["choices"]):
            box["answer"] = box["choices"][index]
            event.set()
        try:
            self._client.answer_callback(callback_id)
        except TelegramAPIError:
            pass

    # ---------------------------------------------------------- agent worker

    def _ensure_loop(self) -> AgentLoop:
        if not self._loop_built:
            self._loop = build_loop(
                self._settings, Mode.INTERACTIVE, confirm=self._confirm, platform="telegram", ask=self._ask
            )
            self._loop_built = True
        assert self._loop is not None
        return self._loop

    def _agent_worker(self) -> None:
        while not self._stopped.is_set():
            self._turn_done.clear()
            try:
                chat_id, text = self._inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            self._current_chat_id = chat_id
            try:
                self._process_turn(chat_id, text)
            except Exception as exc:  # noqa: BLE001 — the daemon must survive any turn
                self._log(f"⚠ Ошибка обработки сообщения: {exc}")
                self._send(chat_id, "Внутренняя ошибка — подробности в логе на машине.")
            finally:
                self._current_chat_id = None
                self._turn_done.set()

    def _process_turn(self, chat_id: int, text: str) -> None:
        loop = self._ensure_loop()
        self._client.send_chat_action(chat_id)
        result = loop.run(text)
        if result.final_text:
            self._send(chat_id, result.final_text)
        if result.exit_reason == EXIT_PROVIDER_ERROR:
            self._send(chat_id, f"⚠ Ошибка провайдера: {result.error}")
        elif result.exit_reason == EXIT_ITERATIONS_LIMIT:
            self._send(
                chat_id,
                "⚠ Не завершил: достигнут лимит итераций за один ход. "
                "Разбейте задачу на шаги.",
            )
        elif result.exit_reason == EXIT_FINAL_TEXT and not result.final_text:
            self._send(chat_id, "(модель вернула пустой ответ)")

    # ------------------------------------------------------- guard's buttons

    def _confirm(self, question: str) -> bool:
        """Interactive confirmation via buttons; silence or denial means no."""
        chat_id = self._current_chat_id
        if chat_id is None:
            return False
        approval_id = uuid.uuid4().hex[:8]
        event = threading.Event()
        box = {"approved": False}
        self._confirmations[approval_id] = (event, box)
        try:
            message = self._client.ask_owner(chat_id, question, approval_id)
        except TelegramAPIError as exc:
            self._confirmations.pop(approval_id, None)
            self._log(f"⚠ Не удалось спросить владельца: {exc} — отказываю")
            return False
        answered = event.wait(self._approval_timeout)
        self._confirmations.pop(approval_id, None)
        if answered:
            decision = "✓ Разрешено" if box["approved"] else "⛔ Отклонено"
        else:
            decision = "⏱ Время вышло — отклонено"
        try:
            self._client.edit_message(chat_id, int(message.get("message_id", 0)), decision)
        except (TelegramAPIError, ValueError):
            pass
        return answered and box["approved"]

    # ----------------------------------------------------------- job worker

    def _job_worker(self) -> None:
        housekeeping_state: dict = {}
        while not self._stopped.is_set():
            self._jobs_done.clear()
            try:
                run_due(
                    self._store,
                    self._settings,
                    running=set(),
                    notify=self._notify_job,
                    log=lambda job, status, brief: self._log(
                        f"⏰ {job.name if job else ''} {status} {brief}".rstrip()
                    ),
                    housekeeping_state=housekeeping_state,
                )
            except Exception as exc:  # noqa: BLE001 — the daemon must survive
                self._log(f"⚠ Тик планировщика упал: {exc}")
            self._jobs_done.set()
            if self._stopped.wait(
                float(self._settings.config.telegram.poll_timeout_seconds)
            ):
                break

    def _notify_job(self, job, result) -> None:
        """Deliver a finished job's result to the owner's chat."""
        chat_id = int(self._owner_id)
        if result.completed:
            body = result.final_text or "(пустой ответ)"
            self._send(chat_id, f"⏰ Задание «{job.name}» готово:\n\n{body}")
        else:
            detail = result.error or f"не завершено: {result.exit_reason}"
            self._send(chat_id, f"⚠ Задание «{job.name}» не завершено: {detail}")

    # ------------------------------------------------- pending write review

    def _send_pending_overview(self, chat_id: int) -> None:
        """`/pending`: staged memory writes with «Принять/Отклонить» buttons."""
        writes = self._pending_store.list()
        if not writes:
            self._send(chat_id, "Отложенных записей памяти нет.")
            return
        for write in writes[:5]:
            if write.diff:
                body = write.diff
            else:
                body = f"(новый файл)\n\n{write.content}"
            if len(body) > 1500:
                body = body[:1500] + "…"
            text = f"📝 Отложенная запись {write.id} · {write.file} ({write.mode or '—'})\n\n{body}"
            try:
                self._client.send_keyboard(
                    chat_id,
                    text,
                    [
                        [
                            ("✅ Принять", f"mem-yes:{write.id}"),
                            ("⛔ Отклонить", f"mem-no:{write.id}"),
                        ]
                    ],
                )
            except TelegramAPIError as exc:
                self._log(f"⚠ Не удалось отправить запись {write.id}: {exc}")
        if len(writes) > 5:
            self._send(chat_id, f"…и ещё {len(writes) - 5}: полный список — reeve pending list.")

    def _handle_pending_decision(
        self, message: dict[str, Any], action: str, write_id: str, callback_query_id: str
    ) -> None:
        """Apply or discard one staged write; edit the keyboard message."""
        accept = action == "mem-yes"
        chat_id = int((message.get("chat") or {}).get("id", 0))
        message_id = int(message.get("message_id", 0))
        try:
            if accept:
                write = self._pending_store.approve(write_id)
                decision = f"✓ Принято — записано в {write.file}"
            else:
                self._pending_store.deny(write_id)
                decision = "✗ Отклонено — запись удалена"
        except PendingError as exc:
            decision = f"⚠ {exc}"
        if chat_id and message_id:
            try:
                self._client.edit_message(chat_id, message_id, decision)
            except (TelegramAPIError, ValueError):
                pass
        try:
            self._client.answer_callback(callback_query_id)
        except TelegramAPIError:
            pass

    # --------------------------------------------------------------- helpers

    def _send(self, chat_id: int, text: str) -> None:
        try:
            self._client.send_message(chat_id, text)
        except TelegramAPIError as exc:
            self._log(f"⚠ Не удалось отправить сообщение: {exc}")

    def _status_text(self) -> str:
        jobs = self._store.all()
        enabled = sum(1 for job in jobs if job.enabled)
        staged = len(self._pending_store.list())
        return (
            f"Reeve v{__version__} · модель: {self._settings.model}\n"
            f"Заданий: {len(jobs)} (включено {enabled}) · отложенных записей: {staged}\n"
            f"Рабочая папка: {self._settings.resolve_workdir()}"
        )

    # ------------------------------------------------------------- threading

    def _spawn(self, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self._threads.append(thread)
