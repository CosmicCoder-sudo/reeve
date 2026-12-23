"""The dispatcher: ready cards → parallel worker processes.

Lives in the `reeve schedule` daemon tick (next to the cron jobs). Each
tick it (1) reaps dead or timed-out runs — the card goes back to ready,
or to blocked after three consecutive failures, (2) claims ready cards
up to `max_workers` and spawns a worker per card: a subprocess
`reeve worker --task <id>` with the worker binding in REEVE_KANBAN_*
env. The worker itself runs one unattended agent turn and reports back
through its own tools; the CAS in the store keeps a zombie run from
closing a card another run owns.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from reeve.config import Settings
from reeve.core.process_id import identity, pid_is_ours
from reeve.core.supervisor import ChildSupervisor
from reeve.kanban.store import KanbanStore


def _guarded_kill(handle: Any) -> None:
    """Kill a worker only when the pid still belongs to our spawn.

    A recycled pid would otherwise receive the SIGKILL meant for a
    timed-out worker — the start-time identity recorded at spawn is
    re-validated first; on mismatch the worker record is abandoned
    (the orphan dies by its own timeout, never by our signal).
    """
    ident = getattr(handle, "reeve_identity", None)
    if ident is None or pid_is_ours(handle.pid, ident.start_time):
        handle.kill()
    supervisor = getattr(handle, "reeve_supervisor", None)
    if supervisor is not None:
        supervisor.dispose()

# Spawn one worker subprocess for a card; returns a handle with .poll().
Spawner = Callable[[str, str], Any]

_MAX_FAILURES_BEFORE_BLOCK = 3


def real_spawner(settings: Settings) -> Spawner:
    """The production spawner: `reeve worker --task <id>` in its own session.

    Each worker gets an owner-death supervisor: if the daemon dies, the
    supervisor reaps the worker (an orphaned worker would keep burning
    API tokens on its card). The spawn records the (pid, start-time)
    identity so the reaper's kill never signals a recycled pid.
    """

    def spawn(task_id: str, run_id: str) -> Any:
        env = dict(os.environ)
        env["REEVE_KANBAN_TASK"] = task_id
        env["REEVE_KANBAN_RUN_ID"] = run_id
        supervisor = ChildSupervisor()
        handle = subprocess.Popen(
            [sys.executable, "-I", "-m", "reeve.cli", "worker", "--task", task_id],
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        supervisor.register(handle.pid)
        handle.reeve_identity = identity(handle.pid)  # for guarded kills
        handle.reeve_supervisor = supervisor
        return handle

    return spawn


def dispatch_once(
    store: KanbanStore,
    settings: Settings,
    state: dict[str, Any],
    *,
    log: Callable[[str], None] | None = None,
    spawner: Spawner | None = None,
) -> int:
    """One dispatch tick; returns how many workers were started.

    `state` is the daemon's holder across ticks: {"workers": {task_id:
    (run_id, handle, started_monotonic)}}. No lock here beyond the
    store's own — the cron jobs lock already serializes daemon ticks.
    """
    spawn = spawner or real_spawner(settings)
    cfg = settings.config.kanban
    if not cfg.enabled:
        return 0
    workers: dict[str, Any] = state.setdefault("workers", {})
    timeout_seconds = cfg.worker_timeout_minutes * 60

    # 1) Reap: dead processes and overdue runs.
    for task_id in list(workers):
        run_id, handle, started = workers[task_id]
        alive = handle.poll() is None if hasattr(handle, "poll") else True
        overdue = (time.monotonic() - started) > timeout_seconds
        if not alive:
            del workers[task_id]
            store.reclaim(task_id, run_id, status="failed", error="воркер завершился без итога")
            if log is not None:
                log(f"карточка {task_id}: воркер умер без итога → в очередь")
        elif overdue:
            del workers[task_id]
            if alive:
                try:
                    _guarded_kill(handle)
                except Exception:  # noqa: BLE001 — best effort
                    pass
            store.reclaim(task_id, run_id, status="timed_out", error=f"воркер не уложился в {cfg.worker_timeout_minutes} мин")
            if log is not None:
                log(f"карточка {task_id}: воркер превысил таймаут → в очередь или в блок")

    # 2) Fill the free slots from the ready queue. Decomposition wake runs
    # first: children whose parents all finished go todo → ready here.
    try:
        promoted = store.recompute_ready()
        if promoted and log is not None:
            log(f"декомпозиция: {promoted} карточек(а) разблокированы — родители завершены")
    except Exception as exc:  # noqa: BLE001 — promotion must not kill dispatch
        if log is not None:
            log(f"декомпозиция: ошибка промоции ({exc})")
    started_count = 0
    while len(workers) < cfg.max_workers:
        task = store.next_ready()
        if task is None:
            break
        task_id = task["id"]
        # Respawn guard + scheduled park: a card may say "not now" — a
        # rate-limited/board-blocked/auth-failed run parks instead of
        # hammering; SCHEDULED_UNTIL waits for a moment, not a human.
        from reeve.kanban.guard import respawn_decision, scheduled_until

        try:
            park_until = scheduled_until(str(task.get("body", "")) + " " + str(task.get("summary", "")))
        except ValueError as exc:
            store.reclaim(task_id, "", status="failed", error=str(exc))
            if log is not None:
                log(f"карточка {task_id}: {exc}")
            continue
        if park_until is not None and park_until > now_dt():
            continue  # parked until its moment — silent, it is by design
        decision = respawn_decision(task, store.runs(task_id), now=now_dt())
        if decision is not None:
            if log is not None:
                log(f"карточка {task_id}: не перезапускаю ({decision})")
            continue
        run_id = os.urandom(8).hex()
        if not store.claim(task_id, run_id):
            continue  # someone else took it between the query and the claim
        try:
            handle = spawn(task_id, run_id)
        except Exception as exc:  # noqa: BLE001 — dispatch must survive
            store.reclaim(task_id, run_id, status="failed", error=f"воркер не запустился: {exc}")
            if log is not None:
                log(f"карточка {task_id}: воркер не запустился ({exc})")
            break
        workers[task_id] = (run_id, handle, time.monotonic())
        pid = handle.pid if hasattr(handle, "pid") else None
        if pid:
            store.set_worker_pid(task_id, run_id, pid)
        started_count += 1
        if log is not None:
            log(f"карточка {task_id}: воркер запущен (run {run_id[:8]}, pid {pid})")
    return started_count


def now_dt() -> datetime:
    return datetime.now()


def run_worker_task(task_id: str, settings: Settings, store: KanbanStore, log: Callable[[str], None] | None = None):
    """One worker turn: unattended guard, kanban-limited budget."""
    task = store.get(task_id)
    if task is None:
        raise ValueError(f"Карточка «{task_id}» не найдена.")
    from reeve.approval import Mode
    from reeve.runtime import build_loop

    prompt = (
        f"{task['body'].strip() or task['title']}\n\n"
        f"Это задание исполнителя канбана: карточка «{task['title']}» (id {task['id']}). "
        "Вы работаете автономно — переспросить некого. По завершении вызовите kanban_complete "
        "с итогом (summary): что сделано и где результат. Если продолжить невозможно, "
        "вызовите kanban_block с причиной. Во время долгой работы отмечайтесь kanban_heartbeat."
    )
    loop = build_loop(
        settings,
        Mode.SCHEDULED,
        platform="scheduled",
        iterations_limit=settings.config.kanban.worker_iterations_limit,
    )
    try:
        return loop.run(prompt)
    finally:
        loop.close()
        if log is not None:
            log(f"воркер карточки {task_id}: ход завершён")
