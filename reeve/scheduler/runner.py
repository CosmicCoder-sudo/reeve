"""Job runner: execute due jobs as fresh unattended sessions.

Each run is a brand-new agent turn (no prior conversation) in the job's
working directory, with the guard in SCHEDULED mode — risky actions are
refused and the refusal is explained to the model. `next_run_at` lives
on the job, so after downtime a missed occurrence is caught up exactly
once (at-most-once), not once per missed slot.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Callable

from reeve.approval import Mode
from reeve.config import Settings
from reeve.core.loop import LoopResult
from reeve.runtime import build_loop
from reeve.scheduler.cron import next_run, parse_cron
from reeve.scheduler.store import Job, JobStore

# (job, status, short note) — one line per processed job.
LogFn = Callable[[Job, str, str], None]
# (job, result) — every processed job with an actual LoopResult; used by
# gateways to deliver the outcome somewhere (e.g. Telegram).
NotifyFn = Callable[[Job, LoopResult], None]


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
    """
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
