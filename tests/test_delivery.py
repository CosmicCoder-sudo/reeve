"""Delivery ledger tests: crash recovery, redelivery markers, inbox flush."""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.gateways.delivery import (  # noqa: E402
    DeliveryLedger,
    DeliveryRow,
    marked_text,
    process_alive,
)


# ------------------------------------------------------------ ledger core


def test_claim_send_deliver_round_trip(tmp_path):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    row = ledger.enqueue(42, "ответ владельцу")
    assert row.status == "pending"
    assert ledger.claim(row.id) is True
    assert ledger.claim(row.id) is False  # CAS: a second claim is refused
    ledger.mark_delivered(row.id)
    assert ledger.get(row.id).status == "delivered"
    assert ledger.due() == []  # delivered rows never come back


def test_failed_row_schedules_retry_then_abandons(tmp_path):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    row = ledger.enqueue(42, "ответ")
    ledger.claim(row.id)
    ledger.mark_failed(row.id)
    fresh = ledger.get(row.id)
    assert fresh.status == "failed" and fresh.attempts == 1
    assert fresh.retry_not_before  # a retry moment is armed
    # Attempts 2 and 3 fail too → abandoned.
    ledger.claim(row.id)
    ledger.mark_failed(row.id)
    ledger.claim(row.id)
    ledger.mark_failed(row.id)
    assert ledger.get(row.id).status == "abandoned"
    assert ledger.due() == []


def test_ledger_persists_across_instances(tmp_path):
    path = tmp_path / "deliveries.json"
    first = DeliveryLedger(path)
    row = first.enqueue(7, "текст")
    second = DeliveryLedger(path)
    assert second.get(row.id) is not None
    assert second.get(row.id).text == "текст"


def test_recover_stale_rearms_dead_owner_rows(tmp_path, monkeypatch):
    """pending/attempting rows owned by a dead pid re-arm with the marker."""
    path = tmp_path / "deliveries.json"
    ledger = DeliveryLedger(path)
    dead = ledger.enqueue(42, "потерянный ответ")
    ledger.claim(dead.id, by_pid=999_999)  # simulate: written by a now-dead process

    fresh = DeliveryLedger(path)
    owed = fresh.recover_stale()
    assert [r.id for r in owed] == [dead.id]
    row = fresh.get(dead.id)
    assert row.status == "pending"
    assert row.marker == "restart"
    assert "перезапускался" in marked_text(row)


def test_recover_leaves_live_owner_alone(tmp_path, monkeypatch):
    path = tmp_path / "deliveries.json"
    ledger = DeliveryLedger(path)
    mine = ledger.enqueue(42, "мой ход")
    ledger.claim(mine.id, by_pid=os.getpid())
    monkeypatch.setattr(
        "reeve.gateways.delivery.process_alive", lambda pid: pid != os.getpid()
    )
    # A live foreign pid owns the row → this boot does not steal it.
    ledger2 = DeliveryLedger(path)
    ledger2.get(mine.id).owner_pid = os.getpid() + 12345
    ledger2._save()
    assert ledger2.recover_stale() == []


def test_process_alive_basics():
    assert process_alive(os.getpid()) is True
    assert process_alive(999_999_999) is False  # almost surely unused pid
    assert process_alive(0) is False


def test_ttl_rows_are_dropped(tmp_path):
    path = tmp_path / "deliveries.json"
    ledger = DeliveryLedger(path)
    row = ledger.enqueue(42, "древнее")
    # Backdate beyond the 24h TTL.
    row.created_at = "2020-01-01T00:00:00"
    ledger._save()
    assert DeliveryLedger(path).recover_stale() == []
    assert DeliveryLedger(path).get(row.id) is None


def test_marked_text_without_marker():
    row = DeliveryRow(id="x", chat_id=1, text="просто ответ", status="pending")
    assert marked_text(row) == "просто ответ"


# ------------------------------------------------------- gateway wiring


def make_gateway(tmp_path, *, failing_client=False):
    from reeve.config import Settings
    from reeve.gateways.telegram import TelegramClient, TelegramGateway

    class _Cfg:
        telegram = type("T", (), {
            "owner_id": "42", "poll_timeout_seconds": 1, "approval_timeout_seconds": 5,
        })()
        scheduler = type("Sch", (), {"path": str(tmp_path / "jobs.json")})()

    settings = type("S", (), {
        "config": _Cfg,
        "telegram_bot_token": "stub",
        "resolve_storage_path": lambda self: tmp_path / "storage" / "reeve.sqlite3",
        "resolve_memory_dir": lambda self: tmp_path / "memory",
    })()

    sent: list[tuple[int, str]] = []

    class _Client(TelegramClient):
        def __init__(self) -> None:
            super().__init__("stub")
            self.fail = failing_client

        def send_message(self, chat_id, text):
            if self.fail:
                from reeve.gateways.telegram import TelegramAPIError

                raise TelegramAPIError("сеть недоступна")
            sent.append((chat_id, text))

    gateway = TelegramGateway(
        settings, client=_Client(), store=None, pending=None, log=lambda *_: None,
    )
    return gateway, sent


def test_final_answer_is_ledgered_and_delivered(tmp_path):
    gateway, sent = make_gateway(tmp_path)
    gateway._send_final(42, "готовый ответ")
    rows = gateway._ledger.all()
    assert rows and rows[-1].status == "delivered"
    assert sent == [(42, "готовый ответ")]


def test_failed_send_is_retried_by_worker(tmp_path):
    gateway, sent = make_gateway(tmp_path, failing_client=True)
    gateway._send_final(42, "ответ при недоступной сети")
    assert sent == []  # the attempt failed
    row = gateway._ledger.all()[-1]
    assert row.status == "failed"
    # The network recovers; the backoff window is simulated as elapsed.
    gateway._client.fail = False
    row.retry_not_before = "2020-01-01T00:00:00"
    gateway._ledger._save()
    for due_row in gateway._ledger.due():
        gateway._attempt_delivery(due_row)
    assert sent and "ответ при недоступной сети" in sent[-1][1]
    assert gateway._ledger.all()[-1].status == "delivered"


def test_inbox_flush_and_replay_round_trip(tmp_path):
    gateway, _sent = make_gateway(tmp_path)
    gateway._inbox.put((42, "первое", None))
    gateway._inbox.put((42, "второе", None))
    gateway.close()  # flushes to disk
    files = list((tmp_path / "storage" / "pending_messages").glob("inbox-*.json"))
    assert len(files) == 1
    # 0600 on the payload (owner-only read).
    assert (os.stat(files[0]).st_mode & 0o077) == 0
    # A fresh gateway replays the queue in order and removes the payload.
    gateway2, _sent2 = make_gateway(tmp_path)
    gateway2._replay_inbox()
    drained = []
    while True:
        try:
            drained.append(gateway2._inbox.get_nowait())
        except queue.Empty:
            break
    assert drained == [(42, "первое", None), (42, "второе", None)]
    assert not files[0].exists()


def test_broken_inbox_payload_is_quarantined(tmp_path):
    gateway, _sent = make_gateway(tmp_path)
    bad = tmp_path / "storage" / "pending_messages" / "inbox-deadbeef.json"
    bad.write_text("{битый json", encoding="utf-8")
    gateway._replay_inbox()
    assert bad.with_suffix(".bad").exists()
    assert gateway._inbox.empty()


def test_run_boots_recovery_and_worker(tmp_path):
    """run() re-arms owed rows and the delivery worker sends them."""
    from reeve.gateways.delivery import DeliveryLedger

    # The row is planted BEFORE the gateway exists: its ledger reads the
    # file at construction, exactly like a real process start.
    ledger = DeliveryLedger(tmp_path / "storage" / "deliveries.json")
    old = ledger.enqueue(42, "ответ из прошлого запуска")
    ledger.claim(old.id, by_pid=999_999_999)

    gateway, sent = make_gateway(tmp_path)
    gateway._client.send_message = lambda chat_id, text: sent.append((chat_id, text))

    stopper = threading.Timer(1.5, gateway._stopped.set)
    stopper.start()
    gateway.run()  # boots, workers run briefly, then stops
    stopper.join()
    assert any("ответ из прошлого запуска" in text for _chat, text in sent)
    assert gateway._ledger.get(old.id).status == "delivered"
