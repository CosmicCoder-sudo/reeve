"""Kanban board storage: SQLite, four tables, CAS on run lifecycle.

tasks — the card (status machine todo → ready → running → done | blocked);
task_runs — one row per worker attempt, handoff data lives here; 
task_events — append-only journal for audit and the human CLI view;
task_links — the decomposition DAG (parent_id waits-on graph): a card with
parents sits in `todo` until every parent is `done`, then `recompute_ready`
promotes it. Edges are validated against cycles at creation — a cycle
would deadlock every involved card in todo forever.

The guards that matter, taken from the big-engine design:
- completing a card is a CAS on `current_run_id` — a zombie worker from a
  previous run cannot close the card of the current one;
- `created/phantom` checks are the caller's business, but every mutation
  of a card by a worker requires the run id from its own environment;
- `consecutive_failures` is a circuit breaker: three dead runs put the
  card into `blocked` instead of looping it forever;
- the claim gate re-checks parents at claim time — a card never reaches a
  worker while an unsatisfied parent is open, whichever writer set ready.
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
CREATE TABLE IF NOT EXISTS task_links (
    parent_id TEXT NOT NULL,
    child_id  TEXT NOT NULL,
    PRIMARY KEY (parent_id, child_id)
);
CREATE INDEX IF NOT EXISTS idx_links_child  ON task_links (child_id);
CREATE INDEX IF NOT EXISTS idx_links_parent ON task_links (parent_id);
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
        # PR acceptance transport ({pr_url} → receipt), bound by the
        # runtime from settings; None = a PR contract refuses with an
        # honest setup hint instead of silently passing.
        self.acceptance_runner: Any = None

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

    # Kinds an owner is told about; everything else (claims, pings) is
    # noise — but the cursor still moves past it, so a later `completed`
    # cannot wedge behind silent rows.
    NOTIFY_KINDS = ("completed", "blocked", "run_failed", "run_timed_out", "promoted")

    def claim_notify_events(self, task_id: str, since_id: int) -> tuple[list[dict[str, Any]], int]:
        """Unseen owner-relevant events + the new cursor (all ids consumed)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, payload, created_at FROM task_events "
                "WHERE task_id = ? AND id > ? ORDER BY id",
                (task_id, since_id),
            ).fetchall()
        interesting = [
            {"id": row["id"], "kind": row["kind"], "payload": row["payload"]}
            for row in rows
            if row["kind"] in self.NOTIFY_KINDS
        ]
        new_cursor = max((row["id"] for row in rows), default=since_id)
        return interesting, new_cursor

    # ------------------------------------------------------- orchestrator

    def create(self, *, title: str, body: str = "", parents: list[str] | None = None) -> dict[str, Any]:
        """Create a card; with `parents` it waits in todo until they are done.

        Decomposition entry: the model fans a big card into children with
        `parents=[...]`. Every parent must exist, edges stay cycle-free —
        a cycle would park every involved card in todo forever.
        """
        title = title.strip()
        body = body.strip()
        if not title:
            raise BoardError("У карточки должно быть название.")
        task_id = uuid.uuid4().hex[:8]
        parent_ids = [pid.strip() for pid in (parents or []) if pid.strip()]
        with self._lock:
            for pid in parent_ids:
                if pid == task_id:
                    raise BoardError("Карточка не может быть своим родителем.")
                if self.get(pid) is None:
                    raise BoardError(f"Родительская карточка «{pid}» не найдена.")
            for pid in parent_ids:
                if self._would_cycle(pid, task_id):
                    raise BoardError(
                        f"Связь «{pid}» → новая карточка создаёт цикл зависимостей — "
                        "такая ветка зависла бы в todo навсегда."
                    )
            self._conn.execute(
                "INSERT INTO tasks (id, title, body, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'todo', ?, ?)",
                (task_id, title, body, _now(), _now()),
            )
            self._event(task_id, "created", title)
            if parent_ids:
                for pid in parent_ids:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO task_links (parent_id, child_id) VALUES (?, ?)",
                        (pid, task_id),
                    )
                self._event(task_id, "waiting_parents", ", ".join(parent_ids))
            else:
                self._conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (task_id,))
                self._event(task_id, "ready", "")
            self._conn.commit()
        return self.get(task_id)

    def parents_of(self, task_id: str) -> list[dict[str, Any]]:
        """The card's parents: id, title, status (order: creation)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.id, t.title, t.status FROM task_links l "
                "JOIN tasks t ON t.id = l.parent_id WHERE l.child_id = ? ORDER BY t.created_at",
                (task_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def children_of(self, task_id: str) -> list[dict[str, Any]]:
        """The card's children: id, title, status."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.id, t.title, t.status FROM task_links l "
                "JOIN tasks t ON t.id = l.child_id WHERE l.parent_id = ? ORDER BY t.created_at",
                (task_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def unlink(self, parent_id: str, child_id: str) -> None:
        """Owner's repair of a wrong dependency edge (model cannot unlink)."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM task_links WHERE parent_id = ? AND child_id = ?",
                (parent_id.strip(), child_id.strip()),
            )
            if cursor.rowcount == 0:
                raise BoardError("Такой связи родитель—ребёнок нет на доске.")
            self._event(child_id.strip(), "unlinked", parent_id.strip())
            self._conn.commit()

    def recompute_ready(self) -> int:
        """Promote todo cards whose parents are all done; returns the count.

        The bottom-up wake: decomposition parks children in todo; when the
        last parent closes, the child goes ready and the dispatcher picks
        it up. Runs after every completion and at each dispatch tick.
        """
        promoted = 0
        with self._lock:
            rows = self._conn.execute("SELECT id FROM tasks WHERE status = 'todo'").fetchall()
            for row in rows:
                task_id = row["id"]
                parents = self._conn.execute(
                    "SELECT t.status FROM task_links l JOIN tasks t ON t.id = l.parent_id "
                    "WHERE l.child_id = ?",
                    (task_id,),
                ).fetchall()
                if not parents:
                    continue  # plain todo card: the owner drives it
                if all(p["status"] == "done" for p in parents):
                    self._conn.execute(
                        "UPDATE tasks SET status = 'ready', updated_at = ? WHERE id = ?",
                        (_now(), task_id),
                    )
                    self._event(task_id, "promoted", "все родители завершены")
                    promoted += 1
            if promoted:
                self._conn.commit()
        return promoted

    def _would_cycle(self, parent_id: str, child_id: str) -> bool:
        """True when adding the edge parent→child closes a cycle.

        The edge means «child waits for parent»; it is cyclic exactly when
        the parent already waits (transitively) on the child. Walking UP
        from the parent: if the child is reachable through parents, the
        new edge closes the loop. A plain diamond (a child waiting on two
        independent parents) is legal and must pass.
        """
        seen: set[str] = set()
        frontier = [parent_id]
        while frontier:
            current = frontier.pop()
            rows = self._conn.execute(
                "SELECT parent_id FROM task_links WHERE child_id = ?", (current,)
            ).fetchall()
            for row in rows:
                pid = row["parent_id"]
                if pid == child_id:
                    return True
                if pid not in seen:
                    seen.add(pid)
                    frontier.append(pid)
        return False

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
        """CAS ready → running; False when someone else took the card.

        The parents gate re-checks dependencies at claim time — a card
        never reaches a worker with an open parent, whichever writer set
        it ready (the single enforcement point for the DAG)."""
        with self._lock:
            open_parents = self._conn.execute(
                "SELECT t.id FROM task_links l JOIN tasks t ON t.id = l.parent_id "
                "WHERE l.child_id = ? AND t.status != 'done'",
                (task_id,),
            ).fetchall()
            if open_parents:
                # Back to todo; recompute_ready will promote it again when
                # the parents close. The event names the blockers.
                self._conn.execute(
                    "UPDATE tasks SET status = 'todo', updated_at = ? WHERE id = ? AND status = 'ready'",
                    (_now(), task_id),
                )
                self._event(task_id, "claim_rejected", "родители не завершены: " + ", ".join(r["id"] for r in open_parents))
                self._conn.commit()
                return False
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
        # Completion evidence: prose referencing t_<hex> cards must point
        # at real ones — invented references are refused before the write.
        from reeve.kanban.guard import check_completion_evidence

        existing = {row["id"] for row in self._conn.execute("SELECT id FROM tasks")}
        check_completion_evidence(summary, existing)
        self._check_pr_acceptance(ctx.task_id, summary)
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
        self.recompute_ready()  # bottom-up wake: children of a done card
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

    def _check_pr_acceptance(self, task_id: str, summary: str) -> None:
        """The completion contract gate: a card that declares a PR contract
        is only done when GitHub proves it (open/merged PR + every
        required check `success` on the current head). The receipt lands
        on the card's event log either way.

        Raises BoardError on any non-success verdict — the card stays in
        flight and the worker retries.
        """
        task = self.get(task_id)
        if task is None:
            return
        from reeve.kanban.pr_acceptance import parse_contract, resolve_pr_url

        try:
            contract = parse_contract(str(task.get("body", "")))
        except ValueError as exc:
            raise BoardError(str(exc)) from exc
        if contract is None or contract[0] == "local-only":
            return
        if self.acceptance_runner is None:
            raise BoardError(
                "Карточка требует PR-суждения (ACCEPT=…), но окружение не настроено: "
                "нужен gh CLI с логином GitHub (gh auth login). Либо исправьте контракт "
                "на ACCEPT=local-only, либо настройте gh и повторите."
            )
        pr_url = resolve_pr_url(contract[0], contract[1], summary)
        if pr_url is None:
            raise BoardError(
                "Контракт требует PR: укажите полный URL (https://github.com/…/pull/N) "
                "в итоге kanban_complete — доказательство завершения обязано быть."
            )
        try:
            receipt = self.acceptance_runner({"pr_url": pr_url})
        except ValueError as exc:
            self._event(task_id, "pr_acceptance", f"infra: {exc}")
            self._conn.commit()
            raise BoardError(
                f"PR-суждение не удалось (infra): {exc}. Карточка остаётся в работе — "
                "проверьте gh auth login и повторите."
            ) from exc
        self._event(
            task_id,
            "pr_acceptance",
            f"{receipt['classification']}: {receipt['detail']} ({pr_url})",
        )
        self._conn.commit()
        if not receipt.get("ok"):
            raise BoardError(
                f"PR-суждение {receipt['classification']}: {receipt['detail']}. "
                "Карточка остаётся в работе — доведите проверки до зелёного и "
                "вызовите kanban_complete снова."
            )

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
