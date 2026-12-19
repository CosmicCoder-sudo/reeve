"""Job runner: execute due jobs as fresh unattended sessions.

Each run is a brand-new agent turn (no prior conversation) in the job's
working directory, with the guard in SCHEDULED mode — risky actions are
refused and the refusal is explained to the model. `next_run_at` lives
on the job, so after downtime a missed occurrence is caught up exactly
once (at-most-once), not once per missed slot. A cross-process flock on
`jobs.lock` keeps several daemons (`reeve schedule`, `reeve telegram`)
from running the same due job twice: one holds the lock for the whole
`run_due` pass, the others skip their tick with a log line.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows: no flock; a single process is assumed
    fcntl = None  # type: ignore[assignment]

from reeve.approval import Mode
from reeve.config import Settings
from reeve.core.loop import LoopResult
from reeve.runtime import build_loop
from reeve.scheduler.cron import next_run, parse_cron
from reeve.scheduler.store import Job, JobStore

# (job, status, short note) — one line per processed job; job=None carries
# daemon-level notes (e.g. "another process is running the jobs").
LogFn = Callable[[Job | None, str, str], None]
# (job, result) — every processed job with an actual LoopResult; used by
# gateways to deliver the outcome somewhere (e.g. Telegram).
NotifyFn = Callable[[Job, LoopResult], None]


@contextmanager
def job_lock(store: JobStore) -> Iterator[bool]:
    """Try to take the cross-process jobs lock; yields False when busy.

    Held for the whole run_due pass, so a job can never execute twice in
    parallel. On Windows (no fcntl) the lock is a no-op.
    """
    if fcntl is None:
        yield True
        return
    fd = os.open(store.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def run_job(job: Job, settings: Settings) -> LoopResult:
    """One scheduled run of one job."""
    loop = build_loop(settings, Mode.SCHEDULED, workdir=Path(job.workdir))
    return loop.run(job.task)


def run_due(
    store: JobStore,
    settings: Settings,
    *,
    running: set[str],
    log: LogFn | None = None,
    notify: NotifyFn | None = None,
) -> int:
    """Run every due job once; return how many jobs were processed.

    `running` is the daemon's set of job ids currently executing — a due
    job already there is marked `skipped_running` instead of running twice.
    `notify`, when given, is called for every job that produced a LoopResult
    (completed or not); jobs that crashed into an exception only reach `log`.
    Another process holding the jobs lock means this tick is skipped entirely.
    """
    with job_lock(store) as acquired:
        if not acquired:
            if log is not None:
                log(None, "skipped_running", "задания исполняет другой процесс")
            return 0
        return _run_due_locked(store, settings, running=running, log=log, notify=notify)


def _run_due_locked(
    store: JobStore,
    settings: Settings,
    *,
    running: set[str],
    log: LogFn | None,
    notify: NotifyFn | None,
) -> int:
    now = datetime.now().astimezone().replace(tzinfo=None)
    processed = 0
    for job in store.due(now):
        try:
            expr = parse_cron(job.cron)
        except ValueError as exc:
            # A corrupted cron must not re-fire every tick: disable the job.
            store.set_enabled(job.id, False)
            store.mark_result(job.id, status="error", error=f"выключено: битый cron ({exc})")
            if log is not None:
                log(job, "error", "выключено: битый cron")
            processed += 1
            continue
        if job.id in running:
            store.mark_result(job.id, status="skipped_running", error="предыдущий запуск ещё не завершён")
            if log is not None:
                log(job, "skipped_running", "предыдущий запуск ещё не завершён")
            processed += 1
            continue
        running.add(job.id)
        try:
            result = run_job(job, settings)
            if result.completed:
                status, error = "ok", ""
            else:
                status, error = "error", result.error or f"не завершено: {result.exit_reason}"
            store.mark_result(
                job.id,
                status=status,
                error=error,
                session_id=result.session_id,
                next_run_at=next_run(expr, now),
            )
            if notify is not None:
                notify(job, result)
        except Exception as exc:  # noqa: BLE001 — the daemon must survive any single job
            store.mark_result(
                job.id, status="error", error=str(exc), next_run_at=next_run(expr, now)
            )
        finally:
            running.discard(job.id)
        fresh = store.get(job.id)
        if log is not None and fresh is not None:
            log(job, fresh.last_status, fresh.last_error)
        processed += 1
    return processed
