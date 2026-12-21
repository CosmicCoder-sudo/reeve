"""Kanban board storage: SQLite, three tables, CAS on run lifecycle.

tasks — the card (status machine todo → ready → running → done | blocked);
task_runs — one row per worker attempt, handoff data lives here; 
task_events — append-only journal for audit and the human CLI view.

The guards that matter, taken from the big-engine design:
- completing a card is a CAS on `current_run_id` — a zombie worker from a
  previous run cannot close the card of the current one;
- `created/phantom` checks are the caller's business, but every mutation
  of a card by a worker requires the run id from its own environment;
- `consecutive_failures` is a circuit breaker: three dead runs put the
  card into `blocked` instead of looping it forever.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id                   TEXT PRIMARY KEY,
    title                TEXT NOT NULL,
    body                 TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'todo',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    current_run_id       TEXT,
    worker_pid           INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    block_reason         TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS task_runs (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'running',
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    worker_pid  INTEGER,
    summary     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS task_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""

_STATUS_TRANSITIONS = {
    "claim": ("ready", "running"),
    "complete": ("running", "done"),
    "block": ("running", "blocked"),
    "unblock": ("blocked", "ready"),
}
MAX_FAILURES_BEFORE_BLOCK = 3


class BoardError(ValueError):
    """Invalid board operation (unknown card, wrong owner, bad state)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class WorkerContext:
    """Who the calling tool is: injected via REEVE_KANBAN_* by the dispatcher."""

    task_id: str
    run_id: str


def worker_context_from_env(env: dict[str, str] | None = None) -> WorkerContext | None:
    """The worker binding, or None when the caller is not a dispatched worker."""
    source = env if env is not None else dict(__import__("os").environ)
    task_id = str(source.get("REEVE_KANBAN_TASK", "")).strip()
    run_id = str(source.get("REEVE_KANBAN_RUN_ID", "")).strip()
    if task_id and run_id:
        return WorkerContext(task_id=task_id, run_id=run_id)
    return None


class KanbanStore:
    """All cards of this machine; WAL, cross-thread, serialized by a lock."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.commit()

    # ------------------------------------------------------------- queries

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row is not None else None

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY created_at", (status,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
            return [dict(row) for row in rows]

    def next_ready(self) -> dict[str, Any] | None:
        """Oldest ready card — the dispatcher claims in creation order."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE status = 'ready' ORDER BY created_at LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None

    def runs(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_runs WHERE task_id = ? ORDER BY started_at", (task_id,)
            ).fetchall()
            return [dict(row) for row in rows]

    def events(self, task_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, payload, created_at FROM task_events WHERE task_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------- orchestrator

    def create(self, *, title: str, body: str = "") -> dict[str, Any]:
        title = title.strip()
        body = body.strip()
        if not title:
            raise BoardError("У карточки должно быть название.")
        task_id = uuid.uuid4().hex[:8]
        with self._lock:
            self._conn.execute(
                "INSERT INTO tasks (id, title, body, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'todo', ?, ?)",
                (task_id, title, body, _now(), _now()),
            )
            self._event(task_id, "created", title)
            self._conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (task_id,))
            self._event(task_id, "ready", "")
            self._conn.commit()
        return self.get(task_id)

    def unblock(self, task_id: str) -> dict[str, Any]:
        self._transition(task_id, "unblock")
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET block_reason = '' WHERE id = ?", (task_id,)
            )
            self._event(task_id, "unblocked", "")
            self._conn.commit()
        return self.get(task_id)

    # ------------------------------------------------------------ dispatch

    def claim(self, task_id: str, run_id: str) -> bool:
        """CAS ready → running; False when someone else took the card."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET status = 'running', current_run_id = ?, updated_at = ? "
                "WHERE id = ? AND status = 'ready'",
                (run_id, _now(), task_id),
            )
            self._conn.execute(
                "INSERT INTO task_runs (id, task_id, status, started_at) VALUES (?, ?, 'running', ?)",
                (run_id, task_id, _now()),
            )
            self._event(task_id, "claimed", run_id)
            self._conn.commit()
            return cursor.rowcount == 1

    def set_worker_pid(self, task_id: str, run_id: str, pid: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET worker_pid = ? WHERE id = ? AND current_run_id = ?",
                (pid, task_id, run_id),
            )
            self._conn.execute(
                "UPDATE task_runs SET worker_pid = ? WHERE id = ? AND task_id = ?",
                (pid, run_id, task_id),
            )
            self._conn.commit()

    def reclaim(self, task_id: str, run_id: str, *, status: str, error: str) -> dict[str, Any]:
        """Close a dead run: the card goes back to ready or, after three
        consecutive failures, to blocked (circuit breaker)."""
        if status not in ("failed", "timed_out"):
            raise BoardError(f"Некорректный статус закрытия запуска: {status}")
        with self._lock:
            task = self.get(task_id)
            if task is None or task["current_run_id"] != run_id:
                raise BoardError(f"Запуск {run_id} карточки {task_id} уже не актуален.")
            failures = int(task["consecutive_failures"]) + 1
            next_status = "blocked" if failures >= MAX_FAILURES_BEFORE_BLOCK else "ready"
            self._conn.execute(
                "UPDATE task_runs SET status = ?, finished_at = ?, summary = ? WHERE id = ?",
                (status, _now(), error[:2000], run_id),
            )
            self._conn.execute(
                "UPDATE tasks SET status = ?, current_run_id = NULL, worker_pid = NULL, "
                "consecutive_failures = ?, block_reason = ?, updated_at = ? WHERE id = ?",
                (next_status, failures, error[:500] if next_status == "blocked" else "", _now(), task_id),
            )
            self._event(task_id, f"run_{status}", f"{error} → {next_status}")
            self._conn.commit()
        return self.get(task_id)

    # -------------------------------------------------------------- worker

    def heartbeat(self, ctx: WorkerContext) -> None:
        """The worker's liveness touch; refuses a run it does not own."""
        self._require_owner(ctx)
        with self._lock:
            self._conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (_now(), ctx.task_id))
            self._conn.commit()

    def complete(self, ctx: WorkerContext, *, summary: str) -> dict[str, Any]:
        """CAS running → done, only for the card's current run."""
        summary = summary.strip()
        if not summary:
            raise BoardError("Пустой итог нельзя записать: расскажите, что сделано (summary).")
        self._require_owner(ctx)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET status = 'done', current_run_id = NULL, worker_pid = NULL, "
                "consecutive_failures = 0, updated_at = ? WHERE id = ? AND current_run_id = ?",
                (_now(), ctx.task_id, ctx.run_id),
            )
            if cursor.rowcount == 0:
                self._conn.rollback()
                raise BoardError("Карточку уже закрыл другой запуск — ваш итог не записан.")
            self._conn.execute(
                "UPDATE task_runs SET status = 'done', finished_at = ?, summary = ? WHERE id = ?",
                (_now(), summary[:4000], ctx.run_id),
            )
            self._event(ctx.task_id, "completed", summary[:2000])
            self._conn.commit()
        return self.get(ctx.task_id)

    def block(self, ctx: WorkerContext, *, reason: str) -> dict[str, Any]:
        reason = reason.strip()
        if not reason:
            raise BoardError("Укажите причину блокировки (reason).")
        self._require_owner(ctx)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET status = 'blocked', current_run_id = NULL, worker_pid = NULL, "
                "block_reason = ?, updated_at = ? WHERE id = ? AND current_run_id = ?",
                (reason[:500], _now(), ctx.task_id, ctx.run_id),
            )
            if cursor.rowcount == 0:
                self._conn.rollback()
                raise BoardError("Карточку уже закрыл другой запуск — блокировка не записана.")
            self._conn.execute(
                "UPDATE task_runs SET status = 'failed', finished_at = ?, summary = ? WHERE id = ?",
                (_now(), f"заблокировано: {reason[:2000]}", ctx.run_id),
            )
            self._event(ctx.task_id, "blocked", reason[:2000])
            self._conn.commit()
        return self.get(ctx.task_id)

    # ------------------------------------------------------------ internals

    def _require_owner(self, ctx: WorkerContext) -> dict[str, Any]:
        task = self.get(ctx.task_id)
        if task is None:
            raise BoardError(f"Карточка «{ctx.task_id}» не найдена.")
        if task["current_run_id"] != ctx.run_id:
            raise BoardError(
                f"Запуск {ctx.run_id} больше не владеет карточкой «{ctx.task_id}» "
                f"(актуальный запуск: {task['current_run_id'] or '—'})."
            )
        return task

    def _transition(self, task_id: str, kind: str) -> None:
        old, new = _STATUS_TRANSITIONS[kind]
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                (new, _now(), task_id, old),
            )
            if cursor.rowcount == 0:
                raise BoardError(f"Карточка «{task_id}» не в статусе «{old}» — переход невозможен.")

    def _event(self, task_id: str, kind: str, payload: str) -> None:
        self._conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            (task_id, kind, payload, _now()),
        )

    def close(self) -> None:
        self._conn.close()


def default_board_path(storage_path: Path) -> Path:
    """kanban.db next to the main database."""
    return Path(storage_path).expanduser().parent / "kanban.db"


def event_lines(events: list[dict[str, Any]]) -> str:
    """The journal tail, human/model-readable."""
    return "\n".join(
        f"[{event['created_at'][:16]}] {event['kind']} {event['payload']}".rstrip()
        for event in events
    )
