"""Email channel: allowlist, drops, threading, poll → turn → reply."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.config import Config, EmailConfig, Settings
from reeve.gateways.email import (
    EmailError,
    EmailGateway,
    is_automated,
    parse_address,
    sender_accepted,
)


def make_settings(tmp_path: Path, *, allowed: list[str] | None = None) -> Settings:
    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )
    settings.config.email = EmailConfig(
        enabled=True,
        address="reeve@owner.example",
        password_env="REEVE_TEST_EMAIL_PASSWORD",
        imap_host="imap.test",
        smtp_host="smtp.test",
        allowed=allowed if allowed is not None else ["owner@example.com"],
    )
    return settings


def make_msg(*, sender="owner@example.com", subject="Отчёт", body="как дела с отчётом?",
             message_id="<m1@example>", auto=False):
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = f"Владелец <{sender}>"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content(body)
    if auto:
        msg["Auto-Submitted"] = "auto-replied"
    return msg


class FakeImap:
    """Scripted UID search/fetch."""

    def __init__(self, messages: dict[bytes, bytes]) -> None:
        self._messages = messages
        self.seen: list[bytes] = []

    def uid_search(self, criterion):
        assert criterion == "UNSEEN"
        return [uid for uid in self._messages if uid not in self.seen]

    def uid_fetch(self, uid):
        return self._messages.get(uid)

    def mark_seen(self, uid):
        self.seen.append(uid)

    def close(self):
        pass


class FakeSmtp:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(self, from_addr, password, to, raw):
        self.sent.append((from_addr, to, raw))

    def close(self):
        pass


def make_message_bytes(msg) -> bytes:
    from email.policy import default as default_policy

    return msg.as_bytes(policy=default_policy)


def make_gateway(settings, imap, smtp, turns: dict[str, str]):
    replies = []

    def on_turn(session_id, text):
        replies.append((session_id, text))
        return turns.get(session_id, "ответ агент")

    gateway = EmailGateway(settings, on_turn=on_turn, imap_factory=lambda: imap, smtp_factory=lambda: smtp)
    return gateway, replies


def test_parse_and_filters():
    assert parse_address("Владелец <Owner@Example.com>") == "owner@example.com"
    assert is_automated(make_msg(auto=True), "bot@example.com") is True
    assert is_automated(make_msg(sender="noreply@x.io"), "noreply@x.io") is True
    good = make_msg()
    assert sender_accepted(good, "owner@example.com", self_address="reeve@owner.example",
                           allowed=["owner@example.com"]) is True
    # A stranger: silence, never a conversation.
    assert sender_accepted(good, "stranger@spam.io", self_address="reeve@owner.example",
                           allowed=["owner@example.com"]) is False
    # Self-mail drops (reply-loop prevention).
    assert sender_accepted(good, "reeve@owner.example", self_address="reeve@owner.example",
                           allowed=["reeve@owner.example"]) is False


def test_password_missing_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("REEVE_TEST_EMAIL_PASSWORD", raising=False)
    settings = make_settings(tmp_path)
    with pytest.raises(EmailError, match="пароль приложения"):
        EmailGateway(settings, on_turn=lambda s, t: "", imap_factory=lambda: FakeImap({})).poll_once()


def test_poll_dispatches_allowed_and_replies_threaded(tmp_path, monkeypatch):
    monkeypatch.setenv("REEVE_TEST_EMAIL_PASSWORD", "app-password")
    settings = make_settings(tmp_path)
    imap = FakeImap({
        b"1": make_message_bytes(make_msg()),
        b"2": make_message_bytes(make_msg(sender="stranger@spam.io")),
        b"3": make_message_bytes(make_msg(auto=True, sender="bot@x.io")),
    })
    smtp = FakeSmtp()
    gateway, replies = make_gateway(settings, imap, smtp, turns={"email-dm-owner@example.com": "отчёт готов"})

    dispatched = gateway.poll_once()
    assert dispatched == 1
    assert imap.seen == [b"1", b"2", b"3"]  # everything marked seen, strangers silently
    session_id, text = replies[0]
    assert session_id == "email-dm-owner@example.com"
    assert "[Тема: Отчёт]" in text and "как дела" in text
    # The reply threads on the inbound Message-ID.
    from_addr, to_addr, raw = smtp.sent[0]
    assert from_addr == "reeve@owner.example" and to_addr == "owner@example.com"
    assert "In-Reply-To: <m1@example>" in raw
    import email as _email

    parsed = _email.message_from_string(raw)
    from email.header import decode_header, make_header

    assert str(make_header(decode_header(parsed["Subject"]))) == "Re: Отчёт"
    body_part = next(p for p in parsed.walk() if p.get_content_type() == "text/plain")
    assert "отчёт готов" in (body_part.get_payload(decode=True) or b"").decode("utf-8")
    # A second poll sees nothing (everything marked seen).
    assert gateway.poll_once() == 0


def test_password_env_missing_value(tmp_path, monkeypatch):
    monkeypatch.setenv("REEVE_TEST_EMAIL_PASSWORD", "")
    settings = make_settings(tmp_path)
    with pytest.raises(EmailError, match="REEVE_TEST_EMAIL_PASSWORD"):
        EmailGateway(settings, on_turn=lambda s, t: "").poll_once()
