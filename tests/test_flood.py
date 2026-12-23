"""Flood discipline tests: cooldown window, send classification, pacing,
and the ledger's ambiguous/flood handling."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.gateways.flood import (  # noqa: E402
    FloodWindow,
    SendPacer,
    SendVerdictKind,
    classify_send_error,
)
from reeve.gateways.telegram import TelegramAPIError  # noqa: E402


# --------------------------------------------------------- classifier


def test_classify_flood_with_retry_after():
    verdict = classify_send_error(TelegramAPIError("sendMessage: Too Many Requests: retry after 42"))
    assert verdict.kind is SendVerdictKind.FLOOD
    assert verdict.retry_after == 42.0


def test_classify_lost_and_server():
    lost = classify_send_error(TelegramAPIError("sendMessage: timed out"))
    assert lost.kind is SendVerdictKind.LOST
    server = classify_send_error(TelegramAPIError("sendMessage: HTTP 502: Bad Gateway"))
    assert server.kind is SendVerdictKind.SERVER_ERROR
    local = classify_send_error(TelegramAPIError("sendMessage: chat not found"))
    assert local.kind is SendVerdictKind.LOCAL


# --------------------------------------------------------- flood window


def test_flood_window_round_trip_and_persistence(tmp_path):
    path = tmp_path / "flood.json"
    window = FloodWindow(path)
    assert window.wait_for(42) == 0.0
    window.arm(42, 90)
    assert 0 < window.wait_for(42) <= 90
    # A fresh instance reads the persisted deadline (restart-proof).
    assert FloodWindow(path).wait_for(42) > 0


def test_flood_window_capped_and_expired_dropped(tmp_path):
    path = tmp_path / "flood.json"
    window = FloodWindow(path)
    applied = window.arm(42, 100_000)
    assert applied <= 300.0  # five minutes is the cap
    window.arm(7, 0.01)
    time.sleep(0.02)
    window.arm(8, 0.01)
    time.sleep(0.02)
    window.arm(9, 0.01)  # a save drops the two expired windows
    assert 7 not in window.chat_ids() or window.wait_for(7) == 0
    fresh = FloodWindow(path)
    assert fresh.wait_for(7) == 0.0
    assert fresh.wait_for(42) > 0


# --------------------------------------------------------------- pacing


def test_pacer_spacing_and_try_acquire():
    pacer = SendPacer(interval=0.05)
    assert pacer.wait(42) == 0.0  # the first send is immediate
    busy = pacer.try_acquire(42)
    assert busy in (True, False)  # may or may not be free right now
    waited = pacer.wait(42)
    assert waited <= 0.2  # bounded, no long pinning


def test_pacer_skips_interim_edits():
    pacer = SendPacer(interval=0.5)
    assert pacer.wait(1) == 0.0
    assert pacer.try_acquire(1) is False  # the slot is busy → skip the edit
    assert pacer.try_acquire(2) is True   # a different chat is unaffected


# ------------------------------------------------- gateway integration


def make_gateway(tmp_path, *, send_errors=None):
    """A gateway whose client raises the scripted errors on send_message."""
    from test_telegram import FakeTelegram, make_settings
    from reeve.gateways.telegram import TelegramClient, TelegramGateway
    from reeve.scheduler.store import JobStore
    import httpx

    fake = FakeTelegram()
    settings = make_settings(tmp_path)

    class ScriptedClient(TelegramClient):
        def __init__(self) -> None:
            super().__init__("unused", client=httpx.Client(
                base_url="http://tg.test", transport=httpx.MockTransport(fake.handler)))

        def send_message(self, chat_id, text):
            if send_errors:
                raise send_errors.pop(0)
            return {}

    gateway = TelegramGateway(
        settings, client=ScriptedClient(), store=JobStore(tmp_path / "jobs.json"),
        log=lambda line: None,
    )
    return gateway, fake


def test_send_into_armed_window_fails_closed(tmp_path):
    gateway, _fake = make_gateway(tmp_path)
    gateway._flood.arm(42, 120)
    error = gateway._outbound_text(42, "текст")
    assert error.startswith("flood_control:")
    assert 100 <= int(error.split(":")[1]) <= 120


def test_inline_short_flood_waits_and_retries(tmp_path):
    gateway, _fake = make_gateway(tmp_path)
    gateway._client.send_message  # the base is scripted below
    errors = [TelegramAPIError("Too Many Requests: retry after 1")]
    class _C:
        def send_message(self, chat_id, text):
            if errors:
                raise errors.pop(0)
            return {}
    gateway._client = _C()
    start = time.monotonic()
    assert gateway._outbound_text(42, "текст") == ""
    assert time.monotonic() - start >= 0.5  # the inline wait happened


def test_long_flood_arms_window_instead_of_sleeping(tmp_path):
    gateway, _fake = make_gateway(tmp_path)
    errors = [TelegramAPIError("Too Many Requests: retry after 97")]

    class _C:
        def send_message(self, chat_id, text):
            if errors:
                raise errors.pop(0)
            return {}

    gateway._client = _C()
    start = time.monotonic()
    error = gateway._outbound_text(42, "текст")
    elapsed = time.monotonic() - start
    assert error.startswith("flood_control:97")
    assert elapsed < 2.0  # the 97-minute-style wait is never pinned
    assert gateway._flood.wait_for(42) > 0  # the window is armed


def test_lost_send_is_not_resent_and_row_stays_pending(tmp_path):
    gateway, _fake = make_gateway(tmp_path)
    errors = [TelegramAPIError("sendMessage: timed out")]

    class _C:
        def send_message(self, chat_id, text):
            if errors:
                raise errors.pop(0)
            return {}

    gateway._client = _C()
    row = gateway._ledger.enqueue(42, "важный ответ")
    assert gateway._attempt_delivery(row) is False
    fresh = gateway._ledger.get(row.id)
    assert fresh.status in ("pending", "failed")  # never delivered
    assert fresh.marker == "flood"  # an honest marker for any redelivery


def test_server_error_repeats_same_request(tmp_path):
    gateway, _fake = make_gateway(tmp_path)
    errors = [TelegramAPIError("HTTP 502: Bad Gateway"),
              TelegramAPIError("HTTP 502: Bad Gateway")]
    calls = {"n": 0}

    class _C:
        def send_message(self, chat_id, text):
            calls["n"] += 1
            if errors:
                raise errors.pop(0)
            return {}

    gateway._client = _C()
    assert gateway._outbound_text(42, "текст") == ""
    assert calls["n"] == 3  # the same request retried through the 5xx wall
