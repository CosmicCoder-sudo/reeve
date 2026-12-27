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

A transient provider failure that hit before any tool went through the
guard gets a bounded re-run (two: 5 and 15 minutes later) instead of
waiting a whole slot. A run is marked `running` at its start, so one that
dies with its process is recorded as interrupted by the next pass under
the lock — never silently lost, never run twice.
"""

from __future__ import annotations

import os
import subprocess
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows: no flock; a single process is assumed
    fcntl = None  # type: ignore[assignment]

from reeve.approval import Mode
from reeve.config import Settings
from reeve.core.estop import estop_engaged
from reeve.core.lease import session_lease
from reeve.core.loop import EXIT_PROVIDER_ERROR, LoopResult
from reeve.core.turn_exit import exit_class
from reeve.runtime import build_loop
from reeve.scheduler.store import (
    STATUS_INTERRUPTED,
    STATUS_RETRYING,
    Job,
    JobError,
    JobStore,
    count_missed_slots,
    job_is_script,
    job_kind,
    next_moment,
    parse_moment,
)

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

# A bounded re-run for a transient failure (idea from a bigger engine):
# the provider was down for a moment, not the job. Only when the run
# died before ANY tool went through the guard — a re-run then repeats
# no side effect. The delays grow, so an outage does not burn them at
# once; after the last one the failure is final for this slot.
RETRY_DELAYS = (timedelta(minutes=5), timedelta(minutes=15))

# Housekeeping (prune + VACUUM per [storage] retention_days) runs at most
# once an hour per daemon; the tick cadence is much finer than that.
HOUSEKEEPING_INTERVAL_SECONDS = 3600


# Housekeeping bookkeeping (throttle stamps) persists next to the database.
_HK_STAMPS = "housekeeping.json"
_AUTO_ARCHIVE_DAYS = 3
_AUTO_ARCHIVE_INTERVAL = 24 * 3600.0
_VACUUM_INTERVAL_DAYS = 30.0


def _load_hk_stamps(settings: Settings) -> dict:
    import json
    from pathlib import Path

    path = Path(settings.resolve_storage_path()).parent / _HK_STAMPS
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_hk_stamps(settings: Settings, stamps: dict) -> None:
    import json
    import os
    from pathlib import Path

    path = Path(settings.resolve_storage_path()).parent / _HK_STAMPS
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(stamps, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def maybe_housekeeping(settings: Settings, state: dict) -> dict | None:
    """Prune old sessions + auto-archive idle ones + compact the DB.

    `state` is the daemon's mutable holder ({"last_monotonic": ...}); the
    caller keeps it alive across ticks so the interval is honored. Returns
    the counts (and "vacuum"/"archived" flags) when a pass actually ran,
    else None. The throttle stamps (auto-archive 24 h, vacuum 30 days)
    persist next to the database — they survive daemon restarts.
    """
    now = time.monotonic()
    last = state.get("last_monotonic")
    stamps = _load_hk_stamps(settings)
    retention_days = int(settings.config.storage.retention_days)
    if retention_days <= 0:
        return None
    if last is not None and now - last < HOUSEKEEPING_INTERVAL_SECONDS:
        return None
    state["last_monotonic"] = now
    from datetime import datetime, timedelta, timezone
    from reeve.storage import Storage

    freed = 0
    archived = 0
    ran_vacuum = False
    storage = Storage(settings.resolve_storage_path())
    try:
        counts = storage.prune_sessions(older_than_days=retention_days, keep=0)
        freed = int(counts.get("sessions", 0)) + int(counts.get("messages", 0))
        # Idle auto-archive: throttled by the persisted 24 h stamp.
        last_archive = stamps.get("last_auto_archive", "")
        archive_due = True
        try:
            if last_archive:
                previous = datetime.fromisoformat(last_archive)
                archive_due = datetime.now(timezone.utc) - previous >= timedelta(
                    seconds=_AUTO_ARCHIVE_INTERVAL
                )
        except ValueError:
            archive_due = True
        if archive_due:
            archived = storage.auto_archive_idle(idle_days=_AUTO_ARCHIVE_DAYS)
            stamps["last_auto_archive"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ran_vacuum = storage.vacuum_if_bloated(
            freed_rows=freed, last_vacuum=stamps.get("last_vacuum", ""),
            min_interval_days=_VACUUM_INTERVAL_DAYS,
        )
        if ran_vacuum:
            stamps["last_vacuum"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        counts["vacuum"] = ran_vacuum
        counts["archived"] = archived
    finally:
        storage.close()
    if ran_vacuum or archive_due:
        _save_hk_stamps(settings, stamps)
    # The disk-full reserve re-arms only after real headroom returns.
    from reeve.core.disk_reserve import rearm_reserve

    counts["reserve"] = rearm_reserve(settings.resolve_storage_path().parent)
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

    The forked session's turn holds the per-session lease: a CLI chat or
    the Telegram gateway already running that session means this run
    skips honestly (`session_busy`) instead of interleaving.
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
    return loop.run(_job_prompt(job, settings))


def _job_prompt(job: Job, settings: Settings) -> str:
    """The task text with the job's own notepad riding in.

    A job that watches for "what's new since last time" needs its cursor:
    the notepad (a tiny KV store next to the job store) is injected into
    every run, and the job updates it through the CLI that the terminal
    tool offers — no model tool of its own.
    """
    from reeve.scheduler.notepad import JobNotepad, injection_block, notepad_path_for
    from reeve.scheduler.store import default_jobs_path

    store_path = Path(settings.config.scheduler.path or default_jobs_path())
    notes = JobNotepad(notepad_path_for(store_path)).notes(job.name)
    return f"{job.task}\n\n{injection_block(job.name, notes)}"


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
    incidents: Any | None = None,
) -> int:
    """Run every due job once; return how many jobs were processed.

    `running` is the daemon's set of job ids currently executing — a due
    job already there is marked `skipped_running` instead of running twice.
    `notify`, when given, is called for every completed job and for failure
    incidents worth alerting (when `incidents` is given the dedup applies:
    an acknowledged incident with the same error signature stays quiet).
    `housekeeping_state`, when given, enables the hourly prune+VACUUM pass
    driven by `[storage] retention_days` (see maybe_housekeeping).
    Another process holding the jobs lock means this tick is skipped
    entirely; the ESTOP sentinel skips the whole tick as well.
    """
    if estop_engaged(settings.resolve_storage_path().parent):
        if log is not None:
            log(None, "skipped_estop", "работа на паузе: установлен ESTOP")
        return 0
    if housekeeping_state is not None:
        try:
            counts = maybe_housekeeping(settings, housekeeping_state)
        except Exception as exc:  # noqa: BLE001 — housekeeping must not kill the daemon
            if log is not None:
                log(None, "housekeeping", f"ошибка чистки: {exc}")
        else:
            if counts is not None and log is not None and counts.get("sessions"):
                log(None, "housekeeping", f"удалено сессий: {counts['sessions']}")
        # The skills curator rides the same hourly pass when enabled:
        # deterministic, zero tokens, archive-is-a-move.
        if getattr(settings.config.skills, "curator", False):
            try:
                from reeve.runtime import resolve_skill_paths
                from reeve.skills.curator import curate_skills

                report = curate_skills(
                    resolve_skill_paths(settings.config, settings.resolve_workdir())[0],
                    now=datetime.now(),
                    stale_days=settings.config.skills.stale_days,
                    archive_days=settings.config.skills.archive_days,
                )
                if (report.stale or report.archived) and log is not None:
                    log(None, "skills-curator", report.summary())
            except Exception as exc:  # noqa: BLE001 — curation must not kill the tick
                if log is not None:
                    log(None, "skills-curator", f"ошибка: {exc}")
    # Owner subscriptions: board/incident events queue for delivery every
    # tick (cheap read when there are no subs). Outside the jobs lock —
    # its own file, its own cursors; a busy daemon tick must not delay it.
    try:
        from reeve.notify import notify_tick

        queued = notify_tick(settings)
        if queued and log is not None:
            log(None, "notify", f"уведомлений в очередь: {queued}")
    except Exception as exc:  # noqa: BLE001 — notifications must not kill the tick
        if log is not None:
            log(None, "notify", f"ошибка подписок: {exc}")
    with job_lock(store) as acquired:
        if not acquired:
            if log is not None:
                log(None, "skipped_running", "задания исполняет другой процесс")
            return 0
        return _run_due_locked(store, settings, running=running, log=log, notify=notify, incidents=incidents)


def _run_due_locked(
    store: JobStore,
    settings: Settings,
    *,
    running: set[str],
    log: LogFn | None,
    notify: NotifyFn | None,
    incidents: Any | None = None,
) -> int:
    now = datetime.now().astimezone().replace(tzinfo=None)
    processed = 0
    # Under the jobs lock no other scheduler is mid-pass: a run still
    # marked `running` that is not running here died with its process.
    # Its outcome is unknown, so it is recorded, not re-run.
    for orphan in store.reap_interrupted(running):
        if log is not None:
            log(orphan, orphan.last_status, orphan.last_error)
        if incidents is not None:
            incidents.record_failure(orphan.id, orphan.last_error, now=now)
        if notify is not None:
            notify(orphan, LoopResult(
                final_text="", completed=False, exit_reason=STATUS_INTERRUPTED,
                error=orphan.last_error,
            ))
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
        # Catch-up policy (per job): skip-mode drops a downtime gap instead
        # of collapsing it into one run; the gap is booked in the ledger.
        if job.catch_up == "skip" and job_kind(job) != "once":
            missed = _missed_for_skip(job, now)
            if missed > 1:
                store.book_ledger(job.id, f"пропущено ×{missed} (политика skip)", at=now)
                store.mark_result(
                    job.id,
                    status="skipped_missed",
                    error=f"пропущено слотов после простоя: {missed} (политика skip)",
                    next_run_at=following,
                )
                if log is not None:
                    log(job, "skipped_missed", f"пропущено слотов: {missed}")
                processed += 1
                continue
        running.add(job.id)
        taken = job.retry_count  # re-runs consumed before this attempt
        armed = False
        try:
            # On disk at once: a run that dies with its process is seen as
            # interrupted, not silently lost.
            try:
                store.mark_running(job.id, next_run_at=following)
            except JobError:
                pass  # a broken store must not stop the run itself
            result = run_job(job, settings)
            if result.completed:
                status, error = "ok", ""
                if incidents is not None:
                    incidents.record_success(job.id, now=now)
            else:
                status, error = "error", result.error or f"не завершено: {result.exit_reason}"
            transient = None if result.completed else _transient_before_any_tool(result)
            if transient is not None and taken < len(RETRY_DELAYS):
                when = now + RETRY_DELAYS[taken]
                note = f"{error} — {transient}, повтор в {when.strftime('%H:%M')}"
                store.arm_retry(job.id, when=when, error=note, next_run_at=following)
                armed = True
                if log is not None:
                    log(job, STATUS_RETRYING, note)
                if notify is not None:
                    # Said now, not after the re-runs run out: the owner
                    # sees why the slot produced nothing yet.
                    notify(job, replace(result, error=note))
            else:
                if job_kind(job) == "once":
                    # A one-shot fires exactly once: after the attempt (or
                    # its last re-run) it leaves the rotation (stays in the
                    # store as a done record).
                    store.set_enabled(job.id, False)
                store.mark_result(
                    job.id,
                    status=status,
                    error=error,
                    session_id=result.session_id,
                    next_run_at=following,
                )
                alert = True
                if incidents is not None and not result.completed:
                    _, alert = incidents.record_failure(job.id, error, now=now)
                if notify is not None and (result.completed or alert):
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
        if log is not None and fresh is not None and not armed:
            log(job, fresh.last_status, fresh.last_error)
        processed += 1
    return processed


def _transient_before_any_tool(result: LoopResult) -> str | None:
    """Why a failed run deserves a re-run, or None.

    Only a transient provider wall (rate limit, timeout, overloaded
    backup) that hit before ANY tool went through the guard: a re-run
    then repeats no side effect. Everything else — a tool ran, the
    model refused, the script failed — is final for this slot.
    """
    if result.completed or result.tools_run:
        return None
    if result.exit_reason != EXIT_PROVIDER_ERROR:
        return None
    text = (result.error or "").lower()
    if any(word in text for word in ("401", "403", "ключ", "auth")):
        return None  # a rejected key does not heal in five minutes
    if exit_class(result) == "provider_transient":
        return "провайдер временно недоступен"
    return None


def _missed_for_skip(job: Job, now: datetime) -> int:
    """Missed slots since the job's last run (0 when unknown or none)."""
    if not job.last_run_at:
        return 0
    try:
        last = parse_moment(job.last_run_at)
    except JobError:
        return 0
    return count_missed_slots(job, last, now)
