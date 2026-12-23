"""Notify subscriptions with cursors: claim, advance, rewind-free flow."""

from __future__ import annotations

import json
from pathlib import Path

from reeve.gateways.delivery import DeliveryLedger
from reeve.kanban.store import KanbanStore, WorkerContext
from reeve.notify import NotifyStore, notify_tick
from reeve.scheduler.incidents import IncidentStore


class _Settings:
    """Just what notify_tick touches."""

    def __init__(self, base: Path) -> None:
        from reeve.config import Config

        self.config = Config()
        self.config.scheduler.path = str(base / "jobs.json")
        self._base = base

    def resolve_storage_path(self) -> Path:
        return self._base / "reeve.sqlite3"


def test_subscription_store_idempotent_and_cursors(tmp_path):
    store = NotifyStore(tmp_path / "jobs.json")
    sub = store.add(topic="kanban", chat_id=42, task_id="abc12345")
    same = store.add(topic="kanban", chat_id=42, task_id="abc12345")
    assert sub.id == same.id  # idempotent subscribe
    assert len(store.list()) == 1
    store.set_cursor(sub.id, last_event_id=7)
    assert store.list()[0].last_event_id == 7
    assert store.remove(sub.id) and not store.list()
    try:
        store.add(topic="космос", chat_id=1)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_kanban_claim_advances_past_silent_kinds(tmp_path):
    board = KanbanStore(tmp_path / "board.sqlite3")
    card = board.create(title="Задача с подпиской")
    # Noise events (claims) + one terminal event; the cursor must pass ALL.
    board.claim(card["id"], "run-1")
    board.complete(WorkerContext(task_id=card["id"], run_id="run-1"), summary="готово")
    events, cursor = board.claim_notify_events(card["id"], 0)
    kinds = [e["kind"] for e in events]
    assert "claimed" not in kinds and "completed" in kinds
    # The cursor is past every row: a second claim sees nothing.
    again, cursor2 = board.claim_notify_events(card["id"], cursor)
    assert again == [] and cursor2 == cursor
    board.close()


def test_notify_tick_queues_and_advances(tmp_path):
    base = tmp_path / "state"
    base.mkdir()
    settings = _Settings(base)
    from reeve.kanban.store import default_board_path

    board = KanbanStore(default_board_path(settings.resolve_storage_path()))
    card = board.create(title="Подписанная карточка")
    store = NotifyStore(base / "jobs.json")
    sub = store.add(topic="kanban", chat_id=42, task_id=card["id"])

    # Tick before anything happens: no cursor movement, no rows.
    assert notify_tick(settings) == 0

    # The card completes → the tick claims, queues and advances.
    run_id = "run-x"
    assert board.claim(card["id"], run_id)
    board.complete(WorkerContext(task_id=card["id"], run_id=run_id), summary="работа сделана")
    assert notify_tick(settings) == 1
    fresh = NotifyStore(base / "jobs.json")  # a new instance reads the saved file
    assert fresh.list()[0].last_event_id >= 3  # past claims and completion
    ledger = DeliveryLedger(base / "deliveries.json")
    rows = ledger.all()
    assert len(rows) == 1 and rows[0].chat_id == 42
    assert "Подписанная карточка" in rows[0].text and "завершена" in rows[0].text
    # A second tick sends nothing new (the cursor dedups).
    assert notify_tick(settings) == 0
    board.close()


def test_incident_subscription_notifies_once(tmp_path):
    base = tmp_path / "state"
    base.mkdir()
    settings = _Settings(base)
    incidents = IncidentStore(base / "jobs.json")
    now = incidents._parse_moment("2026-12-23T10:00") if hasattr(incidents, "_parse_moment") else None
    from datetime import datetime

    row, is_new = incidents.record_failure("nightly", "упал http 500", now=datetime(2026, 12, 23, 10, 0))
    assert is_new
    store = NotifyStore(base / "jobs.json")
    store.add(topic="incidents", chat_id=42)
    assert notify_tick(settings) == 1
    # The same incident (same signature, acked or repeated) does not re-notify.
    assert notify_tick(settings) == 0
    ledger = DeliveryLedger(base / "deliveries.json")
    texts = [row.text for row in ledger.all()]
    assert len(texts) == 1 and "nightly" in texts[0]


def test_notify_tools(tmp_path):
    from reeve.config import Config, Settings

    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )
    settings.config.telegram.owner_id = "424242"
    settings.config.scheduler.path = str(tmp_path / "jobs.json")
    from reeve.notify import build_notify_tools

    subscribe, lister = build_notify_tools(settings)
    out = subscribe.run({"topic": "kanban"}, tmp_path)
    assert "Подписка оформлена" in out
    listing = lister.run({}, tmp_path)
    assert "kanban" in listing and "всё" in listing
    subs_path = tmp_path / "notify-subs.json"
    data = json.loads(subs_path.read_text(encoding="utf-8"))
    assert data["subs"][0]["chat_id"] == 424242
