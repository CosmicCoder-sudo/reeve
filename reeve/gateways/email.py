"""The email channel: the owner talks to the agent over mail.

One poll loop (`reeve email`): IMAP `UID SEARCH UNSEEN` on INBOX, every
message from an ALLOWED sender becomes a turn in its own session (one
session per sender address), the answer goes back over SMTP threaded
(`Re:` + `In-Reply-To`/`References` on the inbound Message-ID).

The safety rails come first: strangers, self-mail and automated
senders (noreply, bulk headers) drop silently — email defaults to
silence, never to conversation. The password is read at connect from
the env var named by `[email] password_env` — it never sits in
config.toml. Sessions run behind the unattended guard: a dangerous
action is refused with an honest pointer to Telegram/desktop, where
approvals can actually be answered.

The IMAP/SMTP clients sit behind one injectable seam each — the
decision logic (allowlist, drops, threading) is pure and testable
offline.
"""

from __future__ import annotations

import email
import os
import email.header
import email.utils
import re
import smtplib
import time
from dataclasses import dataclass
from email.message import Message
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Callable

from reeve.config import Settings

# Automated senders never start a conversation.
_NO_REPLY_MARKS = ("noreply", "no-reply", "mailer-daemon", "postmaster", "bounce", "donotreply")
_AUTOMATED_HEADERS = (("Auto-Submitted", None), ("X-Auto-Response-Suppress", None))
_BULK_PRECEDENCE = ("bulk", "list", "junk")
_MAX_BODY_CHARS = 50_000


class EmailError(Exception):
    """The channel cannot talk to the mail servers (honest, non-fatal)."""


@dataclass
class InboundMessage:
    sender: str  # lowercased address
    subject: str
    message_id: str
    body: str


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    parts = email.header.decode_header(value)
    out = []
    for text, charset in parts:
        if isinstance(text, bytes):
            out.append(text.decode(charset or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out).strip()


def parse_address(raw: str) -> str:
    """The bare lowercased address from a From header."""
    return email.utils.parseaddr(raw or "")[1].strip().lower()


def body_of_message(msg: Message) -> str:
    """Plain-text body: the first text part, HTML stripped naively."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
        # HTML-only mail: strip the tags, keep the words.
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True) or b""
                html = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                return re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I))
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")


def is_automated(msg: Message, sender: str) -> bool:
    """Bots and loops never start a conversation (drop silently)."""
    if any(mark in sender for mark in _NO_REPLY_MARKS):
        return True
    if msg.get("Auto-Submitted") is not None:
        return True
    if msg.get("X-Auto-Response-Suppress") is not None:
        return True
    precedence = (msg.get("Precedence") or "").strip().lower()
    return precedence in _BULK_PRECEDENCE


def sender_accepted(msg: Message, sender: str, *, self_address: str, allowed: list[str]) -> bool:
    """The owner allowlist: exact addresses; everything else is silence.

    Self-mail (the account writing to itself) drops too — a reply loop
    is the classic email-channel death.
    """
    if self_address and sender == self_address.strip().lower():
        return False
    if is_automated(msg, sender):
        return False
    allowed_set = {entry.strip().lower() for entry in allowed if entry.strip()}
    return sender in allowed_set


class EmailGateway:
    """Poll + reply over injected IMAP/SMTP clients."""

    def __init__(
        self,
        settings: Settings,
        *,
        on_turn: Callable[[str, str], str],
        imap_factory: Callable[[], Any] | None = None,
        smtp_factory: Callable[[], Any] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        cfg = settings.config.email
        self._cfg = cfg
        self._settings = settings
        self._on_turn = on_turn  # (session_id, text) → reply text
        self._imap_factory = imap_factory or self._connect_imap
        self._smtp_factory = smtp_factory or self._connect_smtp
        self._log = log or (lambda line: None)
        self._thread_context: dict[str, dict[str, str]] = {}  # sender → {subject, message_id}

    # ------------------------------------------------------------ inbound

    def poll_once(self) -> int:
        """One IMAP pass: fetch unseen, dispatch allowed ones; returns
        how many turns were started."""
        cfg = self._cfg
        if not cfg.address:
            raise EmailError("Не задан [email] address в config.toml.")
        password = _read_password(cfg.password_env)
        imap = self._imap_factory()
        dispatched = 0
        try:
            uids = imap.uid_search("UNSEEN")
            for uid in uids:
                raw = imap.uid_fetch(uid)
                imap.mark_seen(uid)
                if raw is None:
                    continue
                msg = email.message_from_bytes(raw)
                sender = parse_address(str(msg.get("From", "")))
                if not sender_accepted(msg, sender, self_address=cfg.address, allowed=list(cfg.allowed)):
                    continue
                subject = _decode_header(str(msg.get("Subject", "")))
                body = body_of_message(msg).strip()[:_MAX_BODY_CHARS]
                if not body:
                    continue
                text = f"[Тема: {subject}]\n\n{body}" if subject and not subject.startswith("Re:") else body
                self._thread_context[sender] = {
                    "subject": subject or "Reeve",
                    "message_id": str(msg.get("Message-ID", "")).strip(),
                }
                self._log(f"почта: письмо от {sender} — ходу в сессию {sender[:16]}")
                reply = self._on_turn(f"email-dm-{sender}", text)
                self.send_reply(sender, reply)
                dispatched += 1
        finally:
            close = getattr(imap, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 — teardown must not mask the poll
                    pass
        return dispatched

    # ------------------------------------------------------------ outbound

    def send_reply(self, to: str, text: str) -> None:
        cfg = self._cfg
        password = _read_password(cfg.password_env)
        ctx = self._thread_context.get(to, {})
        subject = ctx.get("subject", "Reeve")
        if not subject.startswith("Re:"):
            subject = f"Re: {subject}"
        original = ctx.get("message_id", "")
        msg = MIMEMultipart()
        msg["From"] = cfg.address
        msg["To"] = to
        msg["Subject"] = subject
        if original:
            msg["In-Reply-To"] = original
            msg["References"] = original
        msg["Message-ID"] = f"<reeve-{time.time_ns()}@reeve.local>"
        msg.attach(MIMEText(text[:_MAX_BODY_CHARS], "plain", "utf-8"))
        smtp = self._smtp_factory()
        try:
            smtp.send(cfg.address, password, to, msg.as_string())
        finally:
            close = getattr(smtp, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        self._log(f"почта: ответ отправлен {to}")

    # ------------------------------------------------------------ transports

    def _connect_imap(self) -> Any:
        import imaplib

        cfg = self._cfg
        password = _read_password(cfg.password_env)
        client = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port)
        client.login(cfg.address, password)
        client.select("INBOX")
        return _ImapShim(client)

    def _connect_smtp(self) -> Any:
        cfg = self._cfg
        smtp = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30)
        smtp.ehlo()
        try:
            smtp.starttls()
        except smtplib.SMTPNotSupportedError:
            pass  # a local relay without STARTTLS
        smtp.login(cfg.address, _read_password(cfg.password_env))
        return _SmtpShim(smtp)


class _ImapShim:
    """The seam the gateway actually uses, over imaplib."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def uid_search(self, criterion: str) -> list[str]:
        status, data = self._client.uid("search", None, criterion)
        if status != "OK":
            raise EmailError(f"IMAP search не удался: {status}")
        return (data[0] or b"").split()

    def uid_fetch(self, uid: bytes) -> bytes | None:
        status, data = self._client.uid("fetch", uid, "(RFC822)")
        if status != "OK" or not data or data[0] is None:
            return None
        return data[0][1]

    def mark_seen(self, uid: bytes) -> None:
        try:
            self._client.uid("store", uid, "+FLAGS", "(\\Seen)")
        except Exception:  # noqa: BLE001 — the mark is best-effort
            pass

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._client.logout()
        except Exception:  # noqa: BLE001
            pass


class _SmtpShim:
    def __init__(self, client: Any) -> None:
        self._client = client

    def send(self, from_addr: str, password: str, to: str, raw: str) -> None:
        self._client.sendmail(from_addr, [to], raw)

    def close(self) -> None:
        try:
            self._client.quit()
        except Exception:  # noqa: BLE001
            pass


def _read_password(password_env: str) -> str:
    value = os.environ.get(password_env, "").strip()
    if not value:
        raise EmailError(
            f"Не задан пароль почты: переменная {password_env} пуста. "
            "Положите пароль приложения в .env (значение никогда не попадает в config.toml)."
        )
    return value


def run_email_daemon(settings: Settings, log: Callable[[str], None] | None = None) -> None:
    """`reeve email`: poll → turn → reply, until Ctrl+C."""
    cfg = settings.config.email
    log = log or (lambda line: print(line, flush=True))
    if not cfg.enabled:
        log("Канал почты выключен: [email] enabled = true в config.toml.")
        return
    if not cfg.imap_host or not cfg.smtp_host:
        log("Не заданы [email] imap_host/smtp_host — канал не поднимается.")
        return
    from reeve.server import RpcDispatcher

    dispatcher = RpcDispatcher(settings)

    def on_turn(session_id: str, text: str) -> str:
        result = dispatcher.sessions.send(text, session_id, approval_sink=None)
        return result["reply"] or "(пустой ответ)"

    gateway = EmailGateway(settings, on_turn=on_turn, log=log)
    log(f"Email-канал поднят: {cfg.address} · опрос каждые {cfg.poll_seconds} с · "
        f"разрешены: {', '.join(cfg.allowed) or '(никто)'}")
    while True:
        try:
            gateway.poll_once()
        except EmailError as exc:
            log(f"⚠ почта: {exc}")
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 — the daemon must survive the network
            log(f"⚠ почта: ошибка опроса ({exc.__class__.__name__}: {exc})")
        time.sleep(cfg.poll_seconds)
