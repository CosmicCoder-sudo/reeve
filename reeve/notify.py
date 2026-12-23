"""Owner subscriptions with cursors: board and incident events push out.

A subscription is (topic, subject, destination) plus a CURSOR — the
resume position into the event stream. The `reeve schedule` daemon claims
unseen events each tick (the cursor advances atomically in the claim;
a failed enqueue rewinds it), formats a short Russian message and
appends it to the delivery ledger — the Telegram bot's existing worker
delivers it with the usual flood discipline and retries.

Topics:
- `kanban` (optionally one task): terminal card events — completed,
  blocked, failed runs, promotions. Silent kinds (claims, pings) still
  advance the cursor so a later `completed` cannot wedge behind noise.
- `incidents`: NEW detected job failures (an acknowledged incident stays
  quiet; a changed error opens a new incident and that one notifies).

Delivery reuse is the point: one ledger, one worker, one honest
duplicate marker — not a second notification stack.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOPIC_KANBAN = "kanban"
TOPIC_INCIDENTS = "incidents"
TOPICS = (TOPIC_KANBAN, TOPIC_INCIDENTS)


@dataclass
class Subscription:
    id: str
    topic: str  # kanban | incidents
    chat_id: int  # the delivery ledger routes by it (the Telegram owner)
    task_id: str = ""  # kanban: one card; empty = the whole board
    job_id: str = ""  # incidents: one job; empty = all jobs
    last_event_id: int = 0  # kanban cursor: last claimed task_events.id
    last_seen_at: str = ""  # incidents cursor: last detected incident time
    created_at: str = ""

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


def default_notify_path(jobs_path: Path) -> Path:
    return Path(jobs_path).with_name("notify-subs.json")


class NotifyStore:
    """All subscriptions of this machine; JSON, atomic save, small lock.

    No path → the same convention as jobs.json: next to the database.
    """

    def __init__(self, jobs_path: str | Path | None = None) -> None:
        if jobs_path:
            self._path = default_notify_path(Path(jobs_path).expanduser())
        else:
            from reeve.scheduler.store import default_jobs_path

            self._path = default_notify_path(default_jobs_path())
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._subs: list[dict[str, Any]] | None = None

    def _load(self) -> list[dict[str, Any]]:
        if self._subs is None:
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                self._subs = raw.get("subs", []) if isinstance(raw, dict) else []
            except (OSError, ValueError):
                self._subs = []
        return self._subs

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"subs": self._subs}, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        tmp.replace(self._path)

    def add(self, *, topic: str, chat_id: int, task_id: str = "", job_id: str = "") -> Subscription:
        if topic not in TOPICS:
            raise ValueError(f"Неизвестная тема: {topic} (доступны: {', '.join(TOPICS)})")
        with self._lock:
            subs = self._load()
            for row in subs:
                if (
                    row["topic"] == topic
                    and row.get("task_id", "") == task_id
                    and row.get("job_id", "") == job_id
                    and row["chat_id"] == chat_id
                ):
                    return Subscription(**row)  # already subscribed — idempotent
            sub = Subscription(
                id=uuid.uuid4().hex[:8],
                topic=topic,
                chat_id=chat_id,
                task_id=task_id,
                job_id=job_id,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
            subs.append(sub.as_row())
            self._save()
            return sub

    def remove(self, sub_id: str) -> bool:
        with self._lock:
            subs = self._load()
            kept = [row for row in subs if row["id"] != sub_id]
            if len(kept) == len(subs):
                return False
            self._subs = kept
            self._save()
            return True

    def list(self, topic: str | None = None) -> list[Subscription]:
        with self._lock:
            subs = self._load()
        return [
            Subscription(**row)
            for row in subs
            if topic is None or row["topic"] == topic
        ]

    def set_cursor(self, sub_id: str, *, last_event_id: int | None = None, last_seen_at: str | None = None) -> None:
        with self._lock:
            subs = self._load()
            for row in subs:
                if row["id"] != sub_id:
                    continue
                if last_event_id is not None:
                    row["last_event_id"] = int(last_event_id)
                if last_seen_at is not None:
                    row["last_seen_at"] = last_seen_at
                self._save()
                return


def default_owner_chat(settings: Any) -> int:
    """The delivery destination for tool-created subscriptions."""
    owner = str(settings.config.telegram.owner_id or "").strip()
    return int(owner) if owner.isdigit() else 0


_KIND_TEXT = {
    "completed": "завершена",
    "blocked": "заблокирована",
    "run_failed": "проваленный запуск",
    "run_timed_out": "воркер не уложился",
    "promoted": "разблокирована — родители завершены",
}


def notify_tick(settings: Any) -> int:
    """Claim unseen events and queue them for delivery; returns the count.

    Runs on the `reeve schedule` daemon tick. The cursor advances in the
    same pass as the enqueue (the ledger owns retries from there), so a
    crash between claim and send is at-least-once, never silent loss.
    """
    from pathlib import Path

    from reeve.gateways.delivery import DeliveryLedger
    from reeve.scheduler.incidents import IncidentStore
    from reeve.scheduler.store import default_jobs_path

    jobs_path = Path(settings.config.scheduler.path).expanduser() if settings.config.scheduler.path else default_jobs_path()
    store = NotifyStore(jobs_path)
    subs = store.list()
    if not subs:
        return 0
    # The SAME ledger file the Telegram bot's worker drains.
    ledger = DeliveryLedger(Path(settings.resolve_storage_path()).parent / "deliveries.json")
    enqueued = 0
    kanban_subs = [sub for sub in subs if sub.topic == TOPIC_KANBAN and sub.task_id]
    if kanban_subs:
        from reeve.kanban.store import KanbanStore, default_board_path

        board = KanbanStore(default_board_path(settings.resolve_storage_path()))
        try:
            for sub in kanban_subs:
                task = board.get(sub.task_id)
                if task is None:
                    continue  # the card is gone; the sub idles until GC
                events, cursor = board.claim_notify_events(sub.task_id, sub.last_event_id)
                if cursor > sub.last_event_id:
                    for event in events:
                        kind_text = _KIND_TEXT.get(event["kind"], event["kind"])
                        payload = (event.get("payload") or "")[:160]
                        line = f"Канбан: «{task['title']}» [{task['id']}] — {kind_text}"
                        if payload and event["kind"] in ("completed", "blocked"):
                            line += f": {payload}"
                        ledger.enqueue(sub.chat_id, line)
                        enqueued += 1
                    store.set_cursor(sub.id, last_event_id=cursor)
        finally:
            board.close()
    incident_subs = [sub for sub in subs if sub.topic == TOPIC_INCIDENTS]
    if incident_subs:
        incidents = IncidentStore(jobs_path)
        for sub in incident_subs:
            fresh = [
                row
                for row in incidents.all()
                if row.status == "detected"
                and (not sub.job_id or row.job_id == sub.job_id)
                and row.first_seen_at > sub.last_seen_at
            ]
            if not fresh:
                continue
            for row in fresh:
                text = f"Инцидент [{row.job_id}]: {row.error[:200]}"
                ledger.enqueue(sub.chat_id, text)
                enqueued += 1
            store.set_cursor(sub.id, last_seen_at=max(row.first_seen_at for row in fresh))
    return enqueued


def build_notify_tools(settings: Any) -> tuple[Any, ...]:
    """Model-facing subscription tools (read-only guard class)."""
    from reeve.tools.registry import Tool, json_object_schema

    def subscribe_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        topic = str(args.get("topic", "")).strip()
        task_id = str(args.get("task_id", "")).strip()
        chat_id = default_owner_chat(settings)
        if chat_id <= 0:
            return (
                "Ошибка: не знаю, куда доставлять уведомления — владелец не настроил "
                "telegram.owner_id в config.toml."
            )
        try:
            store = NotifyStore(settings.config.scheduler.path or None)
            sub = store.add(topic=topic, chat_id=chat_id, task_id=task_id)
        except ValueError as exc:
            return f"Ошибка: {exc}"
        if topic == TOPIC_KANBAN and task_id:
            from reeve.kanban.store import KanbanStore, default_board_path

            board = KanbanStore(default_board_path(settings.resolve_storage_path()))
            try:
                task = board.get(task_id)
                if task is not None:
                    # Catch the cursor up to the current tail: only FUTURE
                    # events notify (the reference-core behavior).
                    _, cursor = board.claim_notify_events(task_id, 0)
                    store.set_cursor(sub.id, last_event_id=cursor)
            finally:
                board.close()
        what = f"карточку {task_id}" if task_id else ("доску канбана" if topic == TOPIC_KANBAN else "инциденты заданий")
        return (
            f"Подписка оформлена ({sub.id}): сообщу владельцу в Telegram о событиях — {what}. "
            "Доставка идёт через планировщик, когда он запущен (reeve schedule)."
        )

    def list_run(args: dict[str, Any], workdir: Path) -> str:
        del args, workdir
        store = NotifyStore(settings.config.scheduler.path or None)
        subs = store.list()
        if not subs:
            return "Подписок нет."
        lines = [f"Подписок: {len(subs)}:"]
        for sub in subs:
            subject = sub.task_id or sub.job_id or "всё"
            lines.append(f"- [{sub.id}] {sub.topic} · {subject} · курсор: {sub.last_event_id or sub.last_seen_at or '—'}")
        return "\n".join(lines)

    subscribe = Tool(
        name="notify_subscribe",
        description=(
            "Подписать владельца на события: topic=kanban (task_id — одна карточка; "
            "без неё — вся доска) или topic=incidents (сбои запланированных заданий). "
            "Уведомления уходят владельцу в Telegram при работающем reeve schedule. "
            "Для карточки подписывайтесь, когда владелец просит «скажи, когда закроется»."
        ),
        parameters=json_object_schema(
            {
                "topic": {"type": "string", "description": "kanban или incidents", "enum": ["kanban", "incidents"]},
                "task_id": {"type": "string", "description": "id карточки (для topic=kanban; пусто — вся доска)"},
            },
            ["topic"],
        ),
        approval=None,
        run=subscribe_run,
    )
    lister = Tool(
        name="notify_list",
        description="Показать активные подписки владельца на события.",
        parameters=json_object_schema({}, []),
        approval=None,
        run=list_run,
    )
    return subscribe, lister
