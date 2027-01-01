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
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx

from reeve import __version__
from reeve.approval import Mode
from reeve.config import Settings
from reeve.core.loop import (
    EXIT_FINAL_TEXT,
    EXIT_ITERATIONS_LIMIT,
    EXIT_PROVIDER_ERROR,
    PLAN_DIRECTIVE,
    AgentLoop,
)
from reeve.core.images import ImageError, image_part_from_bytes
from reeve.core.redact import UNAVAILABLE, redact_text
from reeve.gateways.delivery import DeliveryLedger, DeliveryRow, marked_text
from reeve.gateways.deliverables import Deliverable, clean, scan
from reeve.gateways.flood import SendVerdictKind, classify_send_error, FloodWindow, SendPacer
from reeve.gateways.stt import MAX_VOICE_BYTES, transcribe_with_command, transcribe_with_provider
from reeve.pending import PendingError, PendingStore
from reeve.runtime import build_loop, resolve_pending_dir
from reeve.scheduler.runner import run_due
from reeve.scheduler.store import JobStore

TELEGRAM_MESSAGE_LIMIT = 4096
# Long polling needs an HTTP read timeout strictly above the server-side wait.
_POLL_TIMEOUT_HEADROOM = 10.0
# The delivery worker's scan cadence.
_DELIVERY_POLL_SECONDS = 5.0
# Message collection (a bigger engine's text debounce): rapid owner messages
# merge into ONE turn. A new arrival extends the wait by _COLLECT_QUIET, the
# whole wait never exceeds _COLLECT_CAP from the first message.
_COLLECT_QUIET = 0.4
_COLLECT_CAP = 1.2
# Typing bubble refresh period (Telegram's typing status expires in ~5 s).
_TYPING_REFRESH_SECONDS = 2.0
# The merged turn's text cap.
_MERGED_TEXT_CHARS = 6000
# Streaming drafts (stream-is-the-message): the first flush needs enough
# text to be worth a message; edits follow the flood-safe 0.8 s cadence;
# a draft is a preview — the final answer reconciles into it or the
# classic ledgered delivery takes over.
_DRAFT_FIRST_FLUSH_CHARS = 80
_DRAFT_EDIT_INTERVAL = 0.8
_DRAFT_MAX_CHARS = 3900
# A voice reply carries the full text as the caption; Telegram caps
# captions — a longer answer stays text instead of a lying caption.
_VOICE_REPLY_CAPTION_CAP = 1024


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

    def _call_upload(self, method: str, data: dict[str, Any], files: dict[str, Any]) -> dict[str, Any]:
        """A multipart upload (photos, documents) with the same ok/error contract."""
        try:
            response = self._client.post(f"/{method}", data=data, files=files)
        except httpx.HTTPError as exc:
            raise TelegramAPIError(f"{method}: {exc}") from exc
        payload = response.json() if response.status_code == 200 else {}
        if not payload.get("ok"):
            description = payload.get("description") or f"HTTP {response.status_code}"
            raise TelegramAPIError(f"{method}: {description}")
        return payload.get("result") or {}

    def send_document(self, chat_id: int, path: Path) -> dict[str, Any]:
        """Upload a file as a native document attachment."""
        with path.open("rb") as handle:
            return self._call_upload(
                "sendDocument",
                {"chat_id": str(chat_id)},
                {"document": (path.name, handle.read())},
            )

    def send_photo(self, chat_id: int, path: Path) -> dict[str, Any]:
        """Upload an image as a native photo attachment (renders inline)."""
        with path.open("rb") as handle:
            return self._call_upload(
                "sendPhoto",
                {"chat_id": str(chat_id)},
                {"photo": (path.name, handle.read())},
            )

    def send_voice(self, chat_id: int, path: Path, caption: str = "") -> dict[str, Any]:
        """Upload OGG audio as a voice message (the chat's play button)."""
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        with path.open("rb") as handle:
            return self._call_upload("sendVoice", data, {"voice": (path.name, handle.read())})

    def send_audio(self, chat_id: int, path: Path, caption: str = "") -> dict[str, Any]:
        """Upload non-OGG audio as an audio file (a player, a download)."""
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        with path.open("rb") as handle:
            return self._call_upload("sendAudio", data, {"audio": (path.name, handle.read())})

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

    def download_file(self, file_id: str) -> bytes:
        """Any Telegram file's bytes: getFile → /file/bot<token>/<path>."""
        info = self._call("getFile", {"file_id": file_id})
        path = str(info.get("file_path") or "")
        if not path:
            raise TelegramAPIError("getFile не вернул file_path")
        try:
            response = self._client.get(f"/file/bot{self._token}/{path}")
        except httpx.HTTPError as exc:
            raise TelegramAPIError(f"скачивание файла: {exc}") from exc
        if response.status_code != 200:
            raise TelegramAPIError(f"скачивание файла: HTTP {response.status_code}")
        return response.content

    def download_photo(self, file_id: str) -> bytes:
        """The largest photo variant's bytes (same plumbing, photo alias)."""
        return self.download_file(file_id)

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        """A transient status bubble; failures are silently tolerated."""
        try:
            self._call("sendChatAction", {"chat_id": chat_id, "action": action})
        except TelegramAPIError:
            pass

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
        """The guard's question with «Разрешить/Запретить» buttons.

        A question longer than one message (a long shell command) goes out
        as plain chunks first; the button message then points at them.
        Every character must reach the owner before a decision.
        """
        text = f"СТРАЖ · {question}"
        if len(text) > TELEGRAM_MESSAGE_LIMIT - 100:
            # The plain chunker drops the newline at a cut; a question the
            # owner approves goes out character for character.
            for part in _verbatim_chunks(text, TELEGRAM_MESSAGE_LIMIT - 100):
                self._call("sendMessage", {"chat_id": chat_id, "text": part})
            head = question.split(":", 1)[0]
            text = f"СТРАЖ · {head} — полный текст выше ({len(question)} знаков)"
        return self.send_keyboard(
            chat_id,
            text,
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

    def delete_message(self, chat_id: int, message_id: int) -> None:
        """Remove a message (a stale streaming preview)."""
        self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        """Publish the bot command menu (BotFather rules are strict);
        failures are silently tolerated — the menu is cosmetic."""
        try:
            self._call("setMyCommands", {
                "commands": [
                    {"command": name, "description": description}
                    for name, description in commands
                ],
            })
        except TelegramAPIError:
            pass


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


def _verbatim_chunks(text: str, size: int) -> list[str]:
    """Split without losing a character: the chunks join back to the text.

    A cut still prefers a line boundary; the newline stays with the line
    it ends.
    """
    parts: list[str] = []
    rest = text
    while rest:
        cut = min(len(rest), size)
        if cut < len(rest):
            boundary = rest.rfind("\n", 0, cut)
            if boundary > 0:
                cut = boundary + 1
        parts.append(rest[:cut])
        rest = rest[cut:]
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
        # Secret hygiene at the egress boundary: known values from settings.
        from reeve.core.redact import Redactor, collect_secrets

        self._redact_known = Redactor(
            collect_secrets(
                getattr(settings, "api_key", ""),
                getattr(settings, "aux_api_key", ""),
                getattr(settings, "fallback_api_key", ""),
                getattr(settings, "telegram_bot_token", ""),
                *getattr(settings, "secret_sources", {}).values(),
            ),
            allow=list(getattr(getattr(settings.config, "security", None), "allow", [])),
        )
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
        # Inbox items: (chat_id, text, images|None).
        self._inbox: queue.Queue[tuple[int, str, list | None]] = queue.Queue()
        self._confirmations: dict[str, tuple[threading.Event, dict[str, bool]]] = {}
        # Pending clarify questions (ask_owner): ask_id → (event, box).
        self._asks: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        # Streaming drafts (chat_id → state): one Telegram message edited
        # as the answer arrives; sealed by a tool call, reconciled at the end.
        self._drafts: dict[int, dict[str, Any]] = {}
        # The current turn started as a voice note: the answer may go out
        # as a voice message ([telegram] voice_replies = auto, [tts] set).
        self._voice_reply_next = False
        # Chat of the message being processed — the guard asks there.
        self._current_chat_id: int | None = None
        # True while a guard confirmation is on screen: the typing bubble
        # would lie about "thinking" — it is paused for the wait.
        self._approval_wait = threading.Event()
        # Test hooks: turn completion and job tick completion.
        self._turn_done = threading.Event()
        self._jobs_done = threading.Event()
        self._deliveries_done = threading.Event()
        self._threads: list[threading.Thread] = []
        # Final replies are ledgered before sending: a crash between the
        # answer and the Telegram ACK is recovered on the next boot.
        from pathlib import Path as _Path

        storage_dir = _Path(settings.resolve_storage_path()).parent
        self._ledger = DeliveryLedger(storage_dir / "deliveries.json")
        # Inbound messages typed mid-turn, flushed to disk on shutdown and
        # replayed on boot (atomic 0600 payloads).
        self._inbox_dir = storage_dir / "pending_messages"
        self._inbox_dir.mkdir(parents=True, exist_ok=True)
        # Flood discipline: the persisted per-chat cooldown window and the
        # ~1 msg/s outbound slot (sends and edits share one allowance).
        self._flood = FloodWindow(storage_dir / "telegram_flood_cooldown.json")
        self._pacer = SendPacer()

    # ---------------------------------------------------------------- public

    @property
    def confirm(self) -> Callable[[str], bool]:
        """The guard's confirmation callback (buttons in the owner's chat)."""
        return self._confirm

    def run(self) -> None:
        """Blocking daemon: poller in the caller's thread, workers aside."""
        # Boot sweep: replies owed from a previous (crashed) run re-arm as
        # pending with the restart marker; the delivery worker sends them.
        owed = self._ledger.recover_stale()
        if owed:
            self._log(f"↩ К доставке после перезапуска: {len(owed)}")
        self._replay_inbox()
        self._spawn(self._delivery_worker)
        self._spawn(self._agent_worker)
        self._spawn(self._job_worker)
        # The menu is cosmetic — publish best-effort AFTER the workers so
        # a slow Telegram call never delays boot delivery.
        self._publish_command_menu()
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
        self._flush_inbox()
        self._client.close()

    def _publish_command_menu(self) -> None:
        """Publish the bot command menu with BotFather-safe sanitization:
        names to [a-z0-9_], ≤32 chars, lossy names omitted entirely — a
        corrupted menu is worse than none (em/en-dashes are rejected by
        BotFather, so they fold to underscores first)."""
        commands = [
            ("start", "Начать диалог"),
            ("status", "Статус: модель, задания, отложенные записи"),
            ("pending", "Записи памяти, ждущие ревью"),
        ]
        sanitized: dict[str, str] = {}
        for name, description in commands:
            safe = re.sub(r"[^a-z0-9_]", "_", name.lower())[:32]
            if not safe or safe[0].isdigit():
                continue
            sanitized.setdefault(safe, description)  # collision: first wins
        if sanitized:
            try:
                self._client.set_my_commands(list(sanitized.items()))
            except (TelegramAPIError, AttributeError):
                pass  # the menu is cosmetic — never worth failing the boot

    # -------------------------------------------------------- delivery ledger

    def _send_final(self, chat_id: int, text: str) -> None:
        """A final answer: ledgered before sending, redelivered on failure.

        Deliverable mode runs first: mentioned files ship as native
        attachments and the ledger stores the cleaned text, so a
        redelivery replays the answer, not duplicate uploads. When a
        streaming draft exists, the cleaned final text reconciles INTO
        the draft and the ledger row is marked delivered — the stream
        was the delivery; an unreconcilable preview is deleted and the
        classic delivery runs.
        Internal notices (confirmations, typing, overviews) go through
        the plain `_send` — only answers whose loss the owner would
        notice are worth the ledger.
        """
        text = self._ship_deliverables(chat_id, text)
        draft = self._drafts.pop(chat_id, None)
        if draft is not None and draft.get("message_id") and self._reconcile_draft(chat_id, draft, text):
            row = self._ledger.enqueue(chat_id, text)
            self._ledger.mark_delivered(row.id)
            self._deliveries_done.set()
            return
        if draft is not None and draft.get("message_id"):
            try:
                self._client.delete_message(chat_id, draft["message_id"])
            except TelegramAPIError:
                pass  # a stale preview beats a lost answer
        row = self._ledger.enqueue(chat_id, text)
        self._attempt_delivery(row)
        self._deliveries_done.set()

    def _reconcile_draft(self, chat_id: int, draft: dict[str, Any], text: str) -> bool:
        """The final text lands in the streamed message; False → classic path."""
        if len(text) > TELEGRAM_MESSAGE_LIMIT - 100:
            return False
        if self._flood.wait_for(chat_id) > 0:
            return False
        if draft.get("text") == text:
            return True  # the stream already told the whole story
        try:
            self._client.edit_message(chat_id, draft["message_id"], text)
            return True
        except TelegramAPIError:
            return False

    # ------------------------------------------------------------ voice out

    def _try_voice_reply(self, chat_id: int, text: str) -> bool:
        """Answer a voice note with a voice note; False → the text path.

        Discipline: answers past the caption cap stay text (nothing is
        cut), flood windows fall back to text, and the ledger row is
        marked delivered — the voice message WAS the delivery, the
        caption carries the text the owner can read.
        """
        mode = (self._settings.config.telegram.voice_replies or "off").strip().lower()
        if mode != "auto":
            return False
        if len(text) > _VOICE_REPLY_CAPTION_CAP:
            return False  # a cut caption would lie — the answer stays text
        if self._flood.wait_for(chat_id) > 0:
            return False
        tts_config = self._settings.config.tts
        if not (tts_config.command.strip() or tts_config.provider):
            return False
        with tempfile.NamedTemporaryFile(prefix="reeve-reply-", suffix=".audio", delete=False) as tmp:
            out_file = Path(tmp.name)
        try:
            from reeve.gateways.tts import is_ogg, synthesize

            synthesize(tts_config, self._settings.base_url, self._settings.api_key, text, out_file)
            if self._pacer.try_acquire(chat_id):
                if is_ogg(out_file):
                    self._client.send_voice(chat_id, out_file, caption=text)
                else:
                    self._client.send_audio(chat_id, out_file, caption=text)
            else:
                return False  # the pacing slot is busy: text now beats audio later
        except (TelegramAPIError, RuntimeError, ValueError) as exc:
            self._log(f"⚠ Голосовой ответ не удался ({exc}) — уйдёт текстом")
            return False
        finally:
            out_file.unlink(missing_ok=True)
        row = self._ledger.enqueue(chat_id, text)
        self._ledger.mark_delivered(row.id)
        self._deliveries_done.set()
        return True

    # ---------------------------------------------------------- streaming

    def _on_stream_delta(self, delta: str) -> None:
        """A streamed answer chunk joins the per-chat draft; flushes are
        paced, prefix-stable and never canonical — the final answer is."""
        chat_id = self._current_chat_id
        if chat_id is None or not self._settings.config.telegram.stream:
            return
        draft = self._drafts.get(chat_id)
        if draft is None or draft.get("sealed"):
            draft = {"message_id": None, "text": "", "sealed": False, "last_edit": 0.0}
            self._drafts[chat_id] = draft
        draft["text"] += delta
        if draft["message_id"] is None:
            if len(draft["text"]) >= _DRAFT_FIRST_FLUSH_CHARS:
                self._draft_send(chat_id, draft)
            return
        if (
            time.monotonic() - draft["last_edit"] >= _DRAFT_EDIT_INTERVAL
            and len(draft["text"]) <= _DRAFT_MAX_CHARS
        ):
            self._draft_edit(chat_id, draft)

    def _on_stream_tool(self, name: str, arguments: dict, status: str, result: str) -> None:
        """A tool call seals the segment: the next assistant text starts a
        fresh message instead of gluing onto the streamed one."""
        chat_id = self._current_chat_id
        if chat_id is None:
            return
        draft = self._drafts.get(chat_id)
        if draft is not None and draft.get("message_id"):
            draft["sealed"] = True

    def _draft_send(self, chat_id: int, draft: dict[str, Any]) -> None:
        if self._flood.wait_for(chat_id) > 0:
            return  # armed: skip this flush, the next one carries the text
        try:
            result = self._client.send_message(chat_id, draft["text"][:_DRAFT_MAX_CHARS])
            draft["message_id"] = int(result.get("message_id", 0)) or None
            draft["last_edit"] = time.monotonic()
        except TelegramAPIError:
            pass  # the preview is expendable; the ledger owns the answer

    def _draft_edit(self, chat_id: int, draft: dict[str, Any]) -> None:
        if not self._pacer.try_acquire(chat_id):
            return
        try:
            self._client.edit_message(chat_id, draft["message_id"], draft["text"][:_DRAFT_MAX_CHARS])
            draft["last_edit"] = time.monotonic()
        except TelegramAPIError:
            pass

    def _ship_deliverables(self, chat_id: int, text: str) -> str:
        """Upload files the answer mentions; failed ones keep their paths."""
        deliverables = scan(text)
        for deliverable in deliverables:
            error = self._outbound_attachment(chat_id, deliverable)
            if error == "":
                text = clean(text, [deliverable])
            else:
                self._log(f"⚠ Файл «{deliverable.name}» не отправлен ({error}) — путь остался в тексте")
        return text

    def _outbound_attachment(self, chat_id: int, deliverable: Deliverable) -> str:
        """One attachment through the flood window and pacing: "" on success."""
        wait = self._flood.wait_for(chat_id)
        if wait > 0:
            return f"flood_control:{int(wait)}"
        self._pacer.wait(chat_id)
        try:
            if deliverable.kind == "photo":
                self._client.send_photo(chat_id, deliverable.path)
            else:
                self._client.send_document(chat_id, deliverable.path)
            return ""
        except TelegramAPIError as exc:
            verdict = classify_send_error(exc)
            if verdict.kind is SendVerdictKind.FLOOD:
                seconds = verdict.retry_after or 30.0
                self._flood.arm(chat_id, seconds)
                return f"flood_control:{int(seconds)}"
            if verdict.kind is SendVerdictKind.LOST:
                return "lost"
            return f"local: {exc}"

    def _attempt_delivery(self, row: DeliveryRow) -> bool:
        if not self._ledger.claim(row.id):
            return False
        error = self._outbound_text(row.chat_id, marked_text(row))
        if error == "":
            self._ledger.mark_delivered(row.id)
            return True
        if error == "lost":
            # Ambiguous: the request may have landed. Never finalize —
            # the row stays pending for a later redelivery that carries
            # the honest "possible duplicate" marker.
            from datetime import datetime, timedelta

            fresh = self._ledger.get(row.id)
            fresh.marker = row.marker or "flood"
            self._ledger.mark_failed(
                row.id, retry_not_before=datetime.now() + timedelta(seconds=60)
            )
            if fresh.status == "failed":  # abandoned stays abandoned
                fresh.status = "pending"
                self._ledger._save()
            self._log(f"⚠ Доставка {row.id} под вопросом (обрыв) — проверю позже")
            return False
        if error.startswith("flood_control"):
            from datetime import datetime, timedelta

            wait = min(float(error.split(":", 1)[1] or 30), 900.0)
            self._ledger.get(row.id).marker = row.marker or "flood"
            self._ledger.mark_failed(
                row.id, retry_not_before=datetime.now() + timedelta(seconds=wait)
            )
            self._log(f"⚠ Доставка {row.id} ждёт лимита Telegram ({int(wait)} с)")
            return False
        self._ledger.mark_failed(row.id)
        self._log(f"⚠ Доставка {row.id} не удалась: {error} — повторю позже")
        return False

    def _delivery_worker(self) -> None:
        """Retry loop: owed rows from the boot sweep and failed sends."""
        while not self._stopped.is_set():
            self._deliveries_done.clear()
            try:
                for row in self._ledger.due():
                    self._attempt_delivery(row)
            except Exception as exc:  # noqa: BLE001 — the daemon must survive
                self._log(f"⚠ Цикл доставки упал: {exc}")
            self._deliveries_done.set()
            if self._stopped.wait(_DELIVERY_POLL_SECONDS):
                break

    # ------------------------------------------------- inbox flush / replay

    def _flush_inbox(self) -> None:
        """Typed-during-turn messages become atomic 0600 payloads on disk.

        Only the text survives the restart — attached images are dropped
        (they were already downloaded; re-fetching on boot is not worth
        the complexity).
        """
        drained: list[tuple[int, str, list | None]] = []
        while True:
            try:
                drained.append(self._inbox.get_nowait())
            except queue.Empty:
                break
        if not drained:
            return
        import json as _json

        import os as _os

        payload = _json.dumps(
            {"messages": [[chat, text] for chat, text, _img in drained]},
            ensure_ascii=False,
        )
        path = self._inbox_dir / f"inbox-{uuid.uuid4().hex[:8]}.json"
        tmp = path.with_suffix(".tmp")
        try:
            fd = _os.open(tmp, _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
            with _os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            _os.replace(tmp, path)
        except OSError:
            self._log("⚠ Не удалось сбросить очередь сообщений на диск при остановке")

    def _replay_inbox(self) -> None:
        """Boot: queued payloads from a previous run go back into the inbox."""
        import json as _json

        for path in sorted(self._inbox_dir.glob("inbox-*.json")):
            try:
                data = _json.loads(path.read_text(encoding="utf-8"))
                messages = [(int(chat), str(text), None) for chat, text in data.get("messages", [])]
            except (OSError, ValueError, _json.JSONDecodeError):
                path.rename(path.with_suffix(".bad"))  # quarantine, never block boot
                continue
            for item in messages:
                self._inbox.put(item)
            path.unlink()  # only after a successful replay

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
        if message.get("photo"):
            self._handle_photo(message, chat_id)
            return
        if message.get("voice"):
            self._handle_voice(message, chat_id)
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
        if text.startswith("/lang"):
            new_lang = text[5:].strip().lower()
            if new_lang not in ("ru", "en"):
                current = self._reply_language() or "ru (по умолчанию)"
                self._send(chat_id, f"Язык ответов: {current}. Смена: /lang ru или /lang en")
                return
            self.set_reply_language(new_lang)
            from reeve.gateways.reply_language import save_reply_language

            save_reply_language(self._settings, new_lang)
            self._send(chat_id, f"Язык ответов: {new_lang}")
            return
        if text.startswith("/pending"):
            self._send_pending_overview(chat_id)
            return
        if text.startswith("/plan"):
            # A frozen turn: the model plans, nothing executes; the owner
            # approves and the next normal turn follows the plan.
            task = text[5:].strip()
            if not task:
                self._send(chat_id, "Напишите задачу: /plan <что сделать> — план без исполнения.")
                return
            self._route_owner_text(chat_id, PLAN_DIRECTIVE + task)
            return
        self._route_owner_text(chat_id, text)

    def _route_owner_text(self, chat_id: int, text: str) -> None:
        """The tail every owner utterance shares, typed or dictated: a
        pending clarify answer wins, steering into a running turn next,
        the inbox queue last."""
        for _ask_id, (event, box) in list(self._asks.items()):
            if box.get("await_text"):
                box["answer"] = text
                box["await_text"] = False
                event.set()
                return
        if getattr(self, "_turn_running", False):
            # The wheel: guidance into the RUNNING turn — delivered at the
            # next tool-tail boundary, the turn is not stopped or queued.
            loop = self._ensure_loop()
            if loop.steer(text):
                self._send(chat_id, "↪ Руль принят: передам агенту в ходе.")
                return
        self._inbox.put((chat_id, text, None))

    def _handle_voice(self, message: dict[str, Any], chat_id: int) -> None:
        """A dictated voice note becomes text on the normal turn path.

        Download and transcription run in the poller thread (photos do
        the same); every failure is reported in the chat — nothing
        enters the turn silently.
        """
        stt = self._settings.config.telegram
        if not stt.stt_command and not stt.stt_provider:
            self._send(
                chat_id,
                "⚠ Голосовые сообщения не расшифровываются: настройте [telegram] "
                "stt_command (шаблон команды, «{}» — файл голосового) или stt_provider = true.",
            )
            return
        voice = message.get("voice") or {}
        duration = int(voice.get("duration") or 0)
        if duration > stt.stt_max_duration_seconds:
            self._send(
                chat_id,
                f"⚠ Голосовое на {duration} с длиннее лимита {stt.stt_max_duration_seconds} с — "
                "продиктуйте короче или поднимите stt_max_duration_seconds в config.toml.",
            )
            return
        file_id = str(voice.get("file_id") or "")
        self._client.send_chat_action(chat_id)
        try:
            raw = self._client.download_file(file_id)
        except TelegramAPIError as exc:
            self._send(chat_id, f"⚠ Голосовое скачать не удалось: {exc}")
            return
        if len(raw) > MAX_VOICE_BYTES:
            size = f"{len(raw) / (1024 * 1024):.1f} МБ"
            self._send(chat_id, f"⚠ Голосовое слишком большое ({size}) — не расшифровываю.")
            return
        with tempfile.NamedTemporaryFile(prefix="reeve-voice-", suffix=".ogg", delete=False) as tmp:
            tmp.write(raw)
            audio_path = Path(tmp.name)
        try:
            try:
                if stt.stt_command:
                    text = transcribe_with_command(stt.stt_command, audio_path, stt.stt_timeout_seconds)
                else:
                    text = transcribe_with_provider(
                        self._settings.base_url,
                        self._settings.api_key,
                        stt.stt_model,
                        audio_path,
                        timeout=stt.stt_timeout_seconds,
                    )
            except (RuntimeError, ValueError) as exc:
                self._send(chat_id, f"⚠ Голосовое не расшифровано: {exc}")
                return
            self._route_owner_text(chat_id, f"(голосовое сообщение) {text}")
            self._voice_reply_next = True
        finally:
            audio_path.unlink(missing_ok=True)

    def _handle_photo(self, message: dict[str, Any], chat_id: int) -> None:
        """A photo (or an album item) becomes a turn with an attached image.

        The download runs here, in the poller thread, so the agent worker's
        collection window only ever merges already-downloaded items. Album
        items arrive back-to-back and merge in the same window; captions
        ride the text slot. A clarify answer in free text keeps priority.
        """
        for _ask_id, (event, box) in list(self._asks.items()):
            if box.get("await_text"):
                # The owner was asked a question: an image alone cannot
                # answer it — answer text must follow; drop the photo.
                self._log("— картинка во время ожидания текстового ответа пропущена")
                return
        photos = message.get("photo") or []
        file_id = str((photos[-1] or {}).get("file_id", ""))  # the largest variant
        caption = (message.get("caption") or "").strip()
        try:
            raw = self._client.download_photo(file_id)
            part = image_part_from_bytes(raw, source="telegram")
        except (TelegramAPIError, ImageError) as exc:
            self._send(chat_id, f"⚠ Картинку получить не удалось: {exc}")
            return
        self._inbox.put((chat_id, caption, [part]))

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
                self._settings,
                Mode.INTERACTIVE,
                confirm=self._confirm,
                platform="telegram",
                ask=self._ask,
                on_tool_event=self._on_stream_tool,
            )
            lang = self._reply_language()
            if lang:
                self._loop.set_reply_language(lang)
            self._loop_built = True
        assert self._loop is not None
        return self._loop

    def _reply_language(self) -> str | None:
        """The owner's reply-language preference (None = default rules).
        Starts from the persisted state (the /lang command writes it)."""
        if getattr(self, "_reply_lang_value", None) is None:
            from reeve.gateways.reply_language import load_reply_language

            self._reply_lang_value = load_reply_language(self._settings)
        return self._reply_lang_value

    def set_reply_language(self, lang: str | None) -> None:
        self._reply_lang_value = (lang or "").strip().lower() or None
        if self._loop_built and self._loop is not None:
            self._loop.set_reply_language(self._reply_lang_value)

    def _agent_worker(self) -> None:
        while not self._stopped.is_set():
            self._turn_done.clear()
            try:
                first = self._inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            chat_id, text, images = self._collect_turn(first)
            self._current_chat_id = chat_id
            stop_typing = self._start_typing(chat_id)
            try:
                self._turn_running = True
                self._process_turn(chat_id, text, images=images)
            except Exception as exc:  # noqa: BLE001 — the daemon must survive any turn
                self._log(f"⚠ Ошибка обработки сообщения: {exc}")
                self._send(chat_id, "Внутренняя ошибка — подробности в логе на машине.")
            finally:
                stop_typing.set()
                self._current_chat_id = None
                self._turn_running = False
                self._turn_done.set()

    def _collect_turn(self, first: tuple[int, str, list | None]) -> tuple[int, str, list | None]:
        """Merge rapid owner messages into ONE turn (a bigger engine's
        debounce): a new arrival extends the quiet window, the whole wait
        is capped from the first message. Slash commands flush immediately
        (they are handled in the poller before the inbox), and images from
        album items pile onto the same turn.
        """
        chat_id, text, images = first
        texts: list[str] = [text] if text else []
        collected_images: list = list(images or [])
        deadline = time.monotonic() + _COLLECT_CAP
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._stopped.is_set():
                break
            try:
                item = self._inbox.get(timeout=remaining)
            except queue.Empty:
                break
            _chat, more_text, more_images = item
            if more_text:
                texts.append(more_text)
            collected_images.extend(more_images or [])
            # min(first+cap, last+quiet): a late arrival waits only the
            # quiet period, never past the overall cap.
            deadline = min(deadline, time.monotonic() + _COLLECT_QUIET)
        merged = "\n".join(texts)[:_MERGED_TEXT_CHARS]
        return chat_id, merged, collected_images or None

    def _start_typing(self, chat_id: int) -> threading.Event:
        """A keep-alive «typing» bubble for the turn's duration.

        Refreshed every 2 s (the status expires in ~5 s); paused during a
        guard confirmation (the bubble would lie about thinking) and
        stopped by the returned event before the final answer lands.
        """
        self._client.send_chat_action(chat_id)  # the first bubble right away
        stop = threading.Event()

        def _refresh() -> None:
            while not stop.wait(_TYPING_REFRESH_SECONDS):
                if self._approval_wait.is_set():
                    continue
                self._client.send_chat_action(chat_id)

        thread = threading.Thread(target=_refresh, daemon=True)
        thread.start()
        return stop

    def _process_turn(
        self, chat_id: int, text: str, *, followup: bool = False, images: list | None = None
    ) -> None:
        loop = self._ensure_loop()
        # A voice-originated turn may be answered with a voice message;
        # streaming drafts make no sense for audio — collect the whole answer.
        voice_reply = self._voice_reply_next
        self._voice_reply_next = False
        stream = not voice_reply
        result = loop.run(
            text,
            images=images,
            stream=stream,
            on_delta=self._on_stream_delta if stream else None,
        )
        if result.final_text:
            if voice_reply and self._try_voice_reply(chat_id, result.final_text):
                pass  # the voice message was the delivery (caption = the text)
            else:
                self._send_final(chat_id, result.final_text)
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
        if not followup:
            self._drain_process_followup(chat_id)

    def _drain_process_followup(self, chat_id: int) -> None:
        """A finished background process proactively continues the dialog.

        Notices collected after the turn become one synthetic user turn
        (marked «[Фоновый процесс]»); its answer goes to the same chat.
        One hop per message — the follow-up turn does not recurse, so a
        process chain cannot loop the worker.
        """
        if self._loop is None:
            return
        box = getattr(self._loop, "_process_box", None)
        if box is None:
            return
        from reeve.tools.processes import collect_notices, format_notices

        notices = collect_notices(box)
        if not notices:
            return
        self._send(chat_id, "⏮ Фоновая задача завершилась — досказываю.")
        try:
            self._process_turn(chat_id, format_notices(notices), followup=True)
        except Exception as exc:  # noqa: BLE001 — the daemon must survive
            self._log(f"⚠ Ошибка фонового уведомления: {exc}")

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
        # The typing bubble pauses while the owner is deciding.
        self._approval_wait.set()
        try:
            try:
                message = self._client.ask_owner(chat_id, question, approval_id)
            except TelegramAPIError as exc:
                self._log(f"⚠ Не удалось спросить владельца: {exc} — отказываю")
                return False
            answered = event.wait(self._approval_timeout)
        finally:
            self._approval_wait.clear()
            self._confirmations.pop(approval_id, None)
        if answered:
            decision = "✓ Разрешено" if box["approved"] else "⛔ Отклонено"
        else:
            decision = "⏱ Время вышло — отклонено"
        try:
            self._edit(chat_id, int(message.get("message_id", 0)), decision)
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
        """Deliver a finished job's result to the owner's chat (ledgered).

        The turn's diagnostics ride along: an injection-scan finding or a
        dropped prompt cache must reach the owner even when the job
        completed and the model stayed silent about it.
        """
        chat_id = int(self._owner_id)
        notes = getattr(result, "diagnostics", None) or []
        suffix = ""
        if notes:
            suffix = "\n\nПримечания хода:\n" + "\n".join(f"· {note}" for note in notes)
        if result.completed:
            body = result.final_text or "(пустой ответ)"
            self._send_final(chat_id, f"⏰ Задание «{job.name}» готово:\n\n{body}{suffix}")
        else:
            detail = result.error or f"не завершено: {result.exit_reason}"
            self._send_final(chat_id, f"⚠ Задание «{job.name}» не завершено: {detail}{suffix}")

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
                self._edit(chat_id, message_id, decision)
            except (TelegramAPIError, ValueError):
                pass
        try:
            self._client.answer_callback(callback_query_id)
        except TelegramAPIError:
            pass

    # --------------------------------------------------------------- helpers

    def _send(self, chat_id: int, text: str) -> None:
        error = self._outbound_text(chat_id, text)
        if error == "lost":
            self._log("⚠ Ответ мог не дойти (обрыв после отправки) — повторно не шлю")
        elif error.startswith("flood_control"):
            self._log(f"⚠ Лимит Telegram: молчу {error.split(':', 1)[1]} с")
        elif error:
            self._log(f"⚠ Не удалось отправить сообщение: {error}")

    def _outbound_text(self, chat_id: int, text: str, *, retries: int = 3) -> str:
        """The single outbound chokepoint with flood discipline.

        Returns "" on success, "lost" (ambiguous — may have delivered),
        `flood_control:<seconds>` (the persisted window owns the wait) or
        `local: <detail>` for anything else. Secret hygiene fails closed:
        if redaction ever breaks, the placeholder goes out instead of text.
        """
        try:
            redactor = getattr(self, "_redact_known", None)
            text = redactor.redact_text(text) if redactor is not None else redact_text(text)
        except Exception:  # noqa: BLE001 — egress fails closed, never leaks
            text = UNAVAILABLE
        wait = self._flood.wait_for(chat_id)
        if wait > 0:
            return f"flood_control:{int(wait)}"  # zero api calls into a penalty
        self._pacer.wait(chat_id)
        attempt = 0
        while True:
            try:
                self._client.send_message(chat_id, text)
                return ""
            except TelegramAPIError as exc:
                verdict = classify_send_error(exc)
                if verdict.kind is SendVerdictKind.FLOOD:
                    seconds = verdict.retry_after or 30.0
                    if seconds <= 5.0 and attempt < retries:
                        attempt += 1
                        time.sleep(seconds)  # inline wait is cheap
                        continue
                    self._flood.arm(chat_id, seconds)
                    return f"flood_control:{int(seconds)}"
                if verdict.kind is SendVerdictKind.SERVER_ERROR and attempt < retries:
                    attempt += 1
                    time.sleep(min(2**attempt, 4))  # the SAME request, backoff
                    continue
                if verdict.kind is SendVerdictKind.LOST:
                    return "lost"
                return f"local: {exc}"

    def _edit(self, chat_id: int, message_id: int, text: str) -> None:
        """An interim edit: skipped when the slot is busy or flood is armed.

        Telegram counts sends and edits against one allowance — the 0.8s
        edit-only pacing measured in the reference adapter caused most
        penalties, so an edit never waits for the slot.
        """
        if self._flood.wait_for(chat_id) > 0:
            return
        if not self._pacer.try_acquire(chat_id):
            return
        try:
            self._client.edit_message(chat_id, message_id, text)
        except TelegramAPIError:
            pass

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
