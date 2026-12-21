"""Job runner: execute due jobs as fresh unattended sessions.

Each run is a brand-new agent turn (no prior conversation) in the job's
working directory, with the guard in SCHEDULED mode — risky actions are
refused and the refusal is explained to the model. Owner-created script
jobs (job.script) skip the model entirely: the command runs as the owner
in the job's working folder, no tokens spent, no guard involved.
`next_run_at` lives on the job, so after downtime a missed occurrence is
caught up exactly once (at-most-once), not once per missed slot. A
cross-process flock on `jobs.lock` keeps several daemons (`reeve
schedule`, `reeve telegram`) from running the same due job twice: one
holds the lock for the whole `run_due` pass, the others skip their tick
with a log line.
"""

from __future__ import annotations

import os
import subprocess
import time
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
from reeve.scheduler.store import Job, JobError, JobStore, job_is_script, job_kind, next_moment

# (job, status, short note) — one line per processed job; job=None carries
# daemon-level notes (e.g. "another process is running the jobs").
LogFn = Callable[[Job | None, str, str], None]
# (job, result) — every processed job with an actual LoopResult; used by
# gateways to deliver the outcome somewhere (e.g. Telegram).
NotifyFn = Callable[[Job, LoopResult], None]

# Script jobs (owner-created, no model): a runaway command must not hang
# the daemon forever, and the captured output must fit into a report.
SCRIPT_TIMEOUT_SECONDS = 600
_SCRIPT_OUTPUT_CHARS = 2000

# Housekeeping (prune + VACUUM per [storage] retention_days) runs at most
# once an hour per daemon; the tick cadence is much finer than that.
HOUSEKEEPING_INTERVAL_SECONDS = 3600


def maybe_housekeeping(settings: Settings, state: dict) -> dict | None:
    """Prune old sessions + compact the DB when the retention policy is on.

    `state` is the daemon's mutable holder ({"last_monotonic": ...}); the
    caller keeps it alive across ticks so the interval is honored. Returns
    the counts (and "vacuum" flag) when a pass actually ran, else None.
    """
    retention_days = int(settings.config.storage.retention_days)
    if retention_days <= 0:
        return None
    now = time.monotonic()
    last = state.get("last_monotonic")
    if last is not None and now - last < HOUSEKEEPING_INTERVAL_SECONDS:
        return None
    state["last_monotonic"] = now
    from reeve.storage import Storage

    storage = Storage(settings.resolve_storage_path())
    try:
        counts = storage.prune_sessions(older_than_days=retention_days, keep=0)
        counts["vacuum"] = storage.vacuum_if_bloated()
    finally:
        storage.close()
    return counts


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
    """One scheduled run of one job (agent prompt or owner script).

    A `model` pin builds the loop on that model instead of the config
    default. A `context_from` session id forks that session — the run
    continues from its transcript (the fork stays as its own session in
    storage); an unknown id raises like any other broken job setup.
    """
    if job_is_script(job):
        return _run_script(job)
    loop = build_loop(
        settings,
        Mode.SCHEDULED,
        workdir=Path(job.workdir),
        model=job.model.strip() or None,
        platform="scheduled",
    )
    source = job.context_from.strip()
    if source:
        from reeve.storage import Storage

        storage = Storage(settings.resolve_storage_path())
        try:
            fork_id = storage.fork_session(source)
            loop.restore(storage.get_messages(fork_id), fork_id)
        except ValueError as exc:
            # Unknown source session: an honest failed run, not a crash —
            # both the daemon and `reeve jobs run` see a LoopResult.
            return LoopResult(
                final_text="",
                completed=False,
                exit_reason="context_error",
                error=f"не удалось продолжить сессию «{source}»: {exc}",
            )
        finally:
            storage.close()
    return loop.run(job.task)


def _run_script(job: Job) -> LoopResult:
    """Execute an owner-created shell job; no model, no tokens involved.

    The script runs as the owner's user in the job's working folder —
    it is the owner's own command, so the approval guard does not apply
    (the guard governs the model's actions, not the owner's). Output is
    trimmed; a non-zero exit code is an honest failure, not a crash.
    """
    started = time.monotonic()
    try:
        proc = subprocess.run(
            job.script,
            shell=True,
            cwd=job.workdir,
            capture_output=True,
            text=True,
            timeout=SCRIPT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return LoopResult(
            final_text="",
            completed=False,
            exit_reason="script_error",
            seconds=time.monotonic() - started,
            error=f"скрипт не уложился в {SCRIPT_TIMEOUT_SECONDS} с и был остановлен",
        )
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if len(output) > _SCRIPT_OUTPUT_CHARS:
        output = output[:_SCRIPT_OUTPUT_CHARS] + "…(обрезано)"
    ok = proc.returncode == 0
    return LoopResult(
        final_text=output,
        completed=ok,
        exit_reason="script" if ok else "script_error",
        seconds=time.monotonic() - started,
        error="" if ok else f"код выхода {proc.returncode}",
    )


def run_due(
    store: JobStore,
    settings: Settings,
    *,
    running: set[str],
    log: LogFn | None = None,
    notify: NotifyFn | None = None,
    housekeeping_state: dict | None = None,
) -> int:
    """Run every due job once; return how many jobs were processed.

    `running` is the daemon's set of job ids currently executing — a due
    job already there is marked `skipped_running` instead of running twice.
    `notify`, when given, is called for every job that produced a LoopResult
    (completed or not); jobs that crashed into an exception only reach `log`.
    `housekeeping_state`, when given, enables the hourly prune+VACUUM pass
    driven by `[storage] retention_days` (see maybe_housekeeping).
    Another process holding the jobs lock means this tick is skipped entirely.
    """
    if housekeeping_state is not None:
        try:
            counts = maybe_housekeeping(settings, housekeeping_state)
        except Exception as exc:  # noqa: BLE001 — housekeeping must not kill the daemon
            if log is not None:
                log(None, "housekeeping", f"ошибка чистки: {exc}")
        else:
            if counts is not None and log is not None and counts.get("sessions"):
                log(None, "housekeeping", f"удалено сессий: {counts['sessions']}")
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
            following = next_moment(job, now)
        except JobError as exc:
            # A corrupted schedule must not re-fire every tick: disable the job.
            store.set_enabled(job.id, False)
            store.mark_result(job.id, status="error", error=f"выключено: битое расписание ({exc})")
            if log is not None:
                log(job, "error", "выключено: битое расписание")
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
            if job_kind(job) == "once":
                # A one-shot fires exactly once: after the attempt it leaves
                # the rotation (stays in the store as a done record).
                store.set_enabled(job.id, False)
            store.mark_result(
                job.id,
                status=status,
                error=error,
                session_id=result.session_id,
                next_run_at=following,
            )
            if notify is not None:
                notify(job, result)
        except Exception as exc:  # noqa: BLE001 — the daemon must survive any single job
            if job_kind(job) == "once":
                store.set_enabled(job.id, False)
            store.mark_result(
                job.id, status="error", error=str(exc), next_run_at=following
            )
        finally:
            running.discard(job.id)
        fresh = store.get(job.id)
        if log is not None and fresh is not None:
            log(job, fresh.last_status, fresh.last_error)
        processed += 1
    return processed
