"""JSON job store: CRUD, atomic writes, due queries.

Jobs live in a single `jobs.json` (default: next to the SQLite database,
path overridable in `[scheduler]`). Writes are atomic (temp file + rename)
so a crash never leaves a half-written store. `next_run_at` lives on the
job — that is what makes missed occurrences at-most-once: after downtime
the job runs once (catch-up), not once per missed occurrence.

Three schedule forms, exactly one per job (see `job_kind`):
- `cron` — standard 5-field expression;
- `interval` — every N minutes (`interval_minutes`);
- `once` — a single run at an exact moment (`run_at`), disabled after firing.
Any of the three can also arrive as a human phrase via `parse_schedule_phrase`
(«ежедневно в 9:00», «каждые 30 мин», «через 2 часа») and is normalized here.

A job is either an agent task (`task` — a prompt for the model) or an owner-
created shell script (`script`, `no_agent` style): scripts skip the model
entirely and are only creatable through the CLI (`allow_script=True`) — the
`schedule_job` tool has no script surface at all, so an unattended model
can never smuggle a shell command into the calendar.

Old stores that only know `cron` load unchanged: the new fields default
to zero/empty and the cron path is taken.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, fields as dataclass_fields
from datetime import datetime, timedelta
from pathlib import Path

from reeve.config import default_storage_path
from zoneinfo import ZoneInfo

from reeve.scheduler.cron import next_run, parse_cron

_TIME_FORMAT = "%Y-%m-%dT%H:%M"
# Accepted spellings for a one-shot moment; stored normalized to _TIME_FORMAT.
_RUN_AT_FORMATS = (_TIME_FORMAT, "%Y-%m-%d %H:%M")
# Sanity ceiling for an interval: no more than one run per minute over a year.
_MAX_INTERVAL_MINUTES = 525600


class JobError(ValueError):
    """Invalid job data (bad schedule, duplicate name, unknown key)."""


# What `last_status` can hold besides ok / error / skipped_*.
STATUS_RUNNING = "running"          # a run is in flight (written at its start)
STATUS_INTERRUPTED = "interrupted"  # its process died before the run ended
STATUS_RETRYING = "retrying"        # a transient failure; a re-run is armed


@dataclass
class Job:
    id: str
    name: str
    cron: str
    task: str
    workdir: str
    enabled: bool = True
    created_at: str = ""
    next_run_at: str = ""
    last_run_at: str = ""
    last_status: str = ""  # ok | error | skipped_running | running | interrupted | retrying
    last_error: str = ""
    last_session_id: str = ""
    # Alternative schedule forms; exactly one of the three is set.
    interval_minutes: int = 0
    run_at: str = ""  # normalized to _TIME_FORMAT
    # Owner-only shell script (runs instead of the model; empty = agent task).
    script: str = ""
    # Per-job model pin (empty = the config default) and context source:
    # each run forks `context_from` session and continues from its transcript.
    model: str = ""
    context_from: str = ""
    # IANA time zone the cron schedule lives in (empty = the host's local
    # zone). Cron jobs only: intervals count elapsed time, one-shots are
    # already a fixed moment.
    timezone: str = ""
    # Missed-slots policy after downtime: "" (collapse to one catch-up run,
    # the default), "skip" (drop missed slots, run at the next regular
    # moment). An explicit value overrides the global default.
    catch_up: str = ""
    # A bounded re-run for a transient failure that ran no tool: when it
    # is due (empty = none armed) and how many re-runs were taken already.
    # Durable, so a re-run survives a scheduler restart.
    retry_at: str = ""
    retry_count: int = 0


def job_is_script(job: Job) -> bool:
    """Does the job run a shell script instead of the model?"""
    return bool(job.script.strip())


def default_jobs_path() -> Path:
    """`jobs.json` next to the SQLite database."""
    return default_storage_path().parent / "jobs.json"


def _now_iso() -> str:
    return datetime.now().astimezone().strftime(_TIME_FORMAT)


def _parse_moment(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, _TIME_FORMAT)
    except ValueError:
        return None


def parse_moment(raw: str) -> datetime:
    """A strict moment parse (one-shot schedules); Russian error on failure."""
    for fmt in _RUN_AT_FORMATS:
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    raise JobError(
        f"Не удалось разобрать время «{raw}» — ждётся ГГГГ-ММ-ДД ЧЧ:ММ (например «2026-12-25 09:30»)."
    )


# ------------------------------------------------- human schedule phrases

_WEEKDAYS_EN = {
    "monday": 1, "mon": 1, "tuesday": 2, "tue": 2, "wednesday": 3, "wed": 3,
    "thursday": 4, "thu": 4, "friday": 5, "fri": 5,
    "saturday": 6, "sat": 6, "sunday": 0, "sun": 0,
}
_WEEKDAYS_RU = {
    "понедельник": 1, "понедельника": 1, "пн": 1,
    "вторник": 2, "вторника": 2, "вт": 2,
    "среда": 3, "среду": 3, "среды": 3, "ср": 3,
    "четверг": 4, "четверга": 4, "чт": 4,
    "пятница": 5, "пятницу": 5, "пятницы": 5, "пт": 5,
    "суббота": 6, "субботу": 6, "субботы": 6, "сб": 6,
    "воскресенье": 0, "воскресенья": 0, "вс": 0,
}
# English and Russian spellings → minutes; Russian needs the genitive forms too.
_UNITS_MINUTES = {
    "m": 1, "min": 1, "minute": 1, "minutes": 1,
    "мин": 1, "минуту": 1, "минуты": 1, "минут": 1,
    "h": 60, "hr": 60, "hour": 60, "hours": 60,
    "ч": 60, "час": 60, "часа": 60, "часов": 60,
    "d": 1440, "day": 1440, "days": 1440,
    "д": 1440, "день": 1440, "дня": 1440, "дней": 1440,
}
_CLOCK_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)
_QUANTITY_RE = re.compile(r"(\d+)\s*([a-zа-яё]+)", re.IGNORECASE)


def _parse_clock(text: str) -> tuple[int, int]:
    """«9am» → (9, 0), «21:30» → (21, 30), «12pm» → (12, 0); JobError otherwise."""
    match = _CLOCK_RE.search(text)
    if match is None:
        raise JobError(f"Не нашёл время в «{text}» — ждётся ЧЧ:ММ, «9am» или «9:30pm».")
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = (match.group(3) or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    if meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        raise JobError(f"Время «{match.group(0).strip()}» вне диапазона 0:00–23:59.")
    return hour, minute


def _parse_quantity(text: str) -> int:
    """«30 мин» / «2 часа» / «2h» → minutes; JobError on an unknown unit."""
    match = _QUANTITY_RE.search(text)
    if match is None:
        raise JobError(f"Не нашёл длительность в «{text}» — ждётся число и единица (мин/ч/д).")
    unit = match.group(2).lower()
    if unit not in _UNITS_MINUTES:
        raise JobError(
            f"Неизвестная единица «{unit}» — ждутся минуты, часы или дни (мин/ч/д)."
        )
    return int(match.group(1)) * _UNITS_MINUTES[unit]


def parse_schedule_phrase(raw: str) -> dict[str, str | int]:
    """One human phrase → exactly one schedule form for `JobStore.add`.

    Accepts: a 5-field cron expression; a «ГГГГ-ММ-ДД ЧЧ:ММ» moment;
    «через 30 мин» / «in 2h» (one-shot); «каждые 30 мин» / «every 2h»
    (interval); «ежедневно в 9:00» / «every monday 9am» / «по будням в
    9am» (cron). Returns `{"cron": ...}` / `{"every_minutes": ...}` /
    `{"run_at": ...}`; raises JobError in Russian when nothing parses.
    """
    text = raw.strip()
    lowered = text.lower()
    # 1) A verbatim cron expression (5 fields) or an exact moment — pass through.
    try:
        parse_cron(text)
        return {"cron": text}
    except ValueError:
        pass
    try:
        return {"run_at": parse_moment(text).strftime(_TIME_FORMAT)}
    except JobError:
        pass

    # 2) One-shot: «через 30 мин» / «in 2 hours».
    if lowered.startswith(("через ", "in ")):
        minutes = _parse_quantity(text)
        if minutes < 1:
            raise JobError("Задержка должна быть не меньше одной минуты.")
        moment = datetime.now().astimezone().replace(tzinfo=None) + timedelta(minutes=minutes)
        return {"run_at": moment.strftime(_TIME_FORMAT)}

    # 3) Interval: «каждые 30 мин» / «every 2h». A quantity that fails to
    #    parse means a weekday phrase («every monday 9am») — fall through.
    if lowered.startswith(("каждые ", "every ")):
        body = lowered.split(" ", 1)[1]
        try:
            minutes = _parse_quantity(body)
            if minutes < 1:
                raise JobError("Интервал должен быть не меньше одной минуты.")
            return {"every_minutes": minutes}
        except JobError:
            pass

    # 4) Daily / weekday phrases → a cron expression.
    #    Strip the leading article words, resolve the day part, then the clock.
    day_field: str | None = None
    body = lowered
    for word in ("every ", "каждый ", "каждую ", "каждое ", "каждые ", "по ", "on "):
        if body.startswith(word):
            body = body[len(word):]
            break
    for word, field in (
        ("day", "*"), ("день", "*"), ("ежедневно", "*"),
        ("weekdays", "1-5"), ("weekday", "1-5"), ("будни", "1-5"), ("будним", "1-5"), ("будням", "1-5"),
        ("weekends", "6,0"), ("weekend", "6,0"), ("выходные", "6,0"), ("выходным", "6,0"),
    ):
        if body.startswith(word + " ") or body == word or body.startswith(word + ","):
            day_field = field
            body = body[len(word):].strip()
            break
    if day_field is None:
        first_word = body.split(" ", 1)[0].rstrip("s")
        for table in (_WEEKDAYS_EN, _WEEKDAYS_RU):
            if first_word in table:
                day_field = str(table[first_word])
                body = body.split(" ", 1)[1] if " " in body else ""
                break
    hour, minute = _parse_clock(body)
    return {"cron": f"{minute} {hour} * * {day_field if day_field is not None else '*'}"}


def job_kind(job: Job) -> str:
    """Which schedule form the job uses: cron | interval | once."""
    if job.interval_minutes > 0:
        return "interval"
    if job.run_at:
        return "once"
    return "cron"


def schedule_label(job: Job) -> str:
    """Human-readable schedule for listings and confirmations."""
    kind = job_kind(job)
    if kind == "interval":
        label = f"каждые {job.interval_minutes} мин"
    elif kind == "once":
        label = f"однократно {job.run_at.replace('T', ' ')}"
    else:
        label = f"cron: {job.cron}"
        if job.timezone.strip():
            label += f" ({job.timezone.strip()})"
    if job_is_script(job):
        label += " · скрипт (без модели)"
    if job.model.strip():
        label += f" · модель: {job.model.strip()}"
    return label


_MISSED_CAP = 50


def count_missed_slots(job: Job, last_moment: datetime, now: datetime) -> int:
    """How many run slots the job missed between its last run and `now` (capped).

    Interval jobs count elapsed intervals; cron jobs iterate the schedule.
    One-shots never miss (their moment is fixed and handled by the runner).
    """
    if job_kind(job) == "once" or last_moment >= now:
        return 0
    if job_kind(job) == "interval":
        elapsed = (now - last_moment).total_seconds() / 60
        return min(int(elapsed // max(job.interval_minutes, 1)), _MISSED_CAP)
    missed = 0
    cursor = last_moment
    try:
        while missed < _MISSED_CAP:
            following = next_moment(job, cursor)
            if following > now:
                break
            missed += 1
            cursor = following
    except JobError:
        return missed
    return missed


def next_moment(job: Job, after: datetime) -> datetime:
    """The next run moment of a job, computed from `after`.

    Interval jobs restart from `after` (a missed stretch during downtime
    collapses into the single catch-up run the caller already does —
    at-most-once stays intact). One-shot jobs keep their fixed moment.
    A cron job with a timezone pin iterates the schedule in that zone
    and comes back as a naive local moment. Raises JobError for a
    corrupted schedule (the runner then disables the job instead of
    re-firing every tick).
    """
    kind = job_kind(job)
    if kind == "interval":
        return after + timedelta(minutes=job.interval_minutes)
    if kind == "once":
        moment = _parse_moment(job.run_at)
        if moment is None:
            raise JobError(f"битый момент однократного запуска: {job.run_at!r}")
        return moment
    return _cron_next(job.cron, after, job.timezone)


def _zone(name: str) -> ZoneInfo:
    """The pinned IANA zone; a typo must be named, not guessed."""
    try:
        return ZoneInfo(name)
    except KeyError as exc:  # ZoneInfoNotFoundError subclasses KeyError
        raise JobError(
            f"неизвестный часовой пояс «{name}» — нужно имя IANA, например Europe/Moscow"
        ) from exc


def _cron_next(cron: str, after: datetime, tz_name: str = "") -> datetime:
    """The next cron occurrence; with a pin, the schedule lives in that
    zone (`after` is naive local) and the moment comes back naive local."""
    try:
        expr = parse_cron(cron)
    except ValueError as exc:
        raise JobError(str(exc)) from exc
    if not tz_name:
        return next_run(expr, after)
    zone = _zone(tz_name)
    local_zone = datetime.now().astimezone().tzinfo
    after_in_zone = after.replace(tzinfo=local_zone).astimezone(zone).replace(tzinfo=None)
    following = next_run(expr, after_in_zone)
    return following.replace(tzinfo=zone).astimezone(local_zone).replace(tzinfo=None)


class JobStore:
    """All jobs of this machine; loads lazily, saves atomically.

    A capped execution ledger rides in the same JSON: collapse/skip
    decisions after downtime are booked as one `missed ×N` row each, so
    the history shows the gap instead of silently swallowing it.
    """

    _LEDGER_CAP = 200

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path).expanduser() if path else default_jobs_path()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._jobs: list[Job] = []
        self._ledger: list[dict] = []
        self._proposals: list[dict] = []
        self._mtime: float = -1.0
        self._load()
        self._remember_mtime()

    # ------------------------------------------------------------ public API

    @property
    def path(self) -> Path:
        return self._path

    def all(self) -> list[Job]:
        self._reload_if_changed()
        return sorted(self._jobs, key=lambda job: job.name)

    def ledger(self) -> list[dict]:
        """Execution ledger, oldest first (collapse/skip decisions)."""
        return list(self._ledger)

    def book_ledger(self, job_id: str, note: str, *, at: datetime) -> None:
        self._reload_if_changed()
        self._ledger.append({"at": at.strftime(_TIME_FORMAT), "job_id": job_id, "note": note})
        self._ledger = self._ledger[-self._LEDGER_CAP:]
        self._save()

    def get(self, key: str) -> Job | None:
        """By id or by exact name."""
        for job in self._jobs:
            if job.id == key or job.name == key:
                return job
        return None

    def add(
        self,
        *,
        name: str,
        task: str = "",
        workdir: str | Path,
        cron: str = "",
        every_minutes: int = 0,
        run_at: str = "",
        schedule: str = "",
        script: str = "",
        allow_script: bool = False,
        model: str = "",
        context_from: str = "",
        catch_up: str = "",
        timezone: str = "",
        enabled: bool = True,
    ) -> Job:
        """Create a job; `schedule` accepts a human phrase (see
        parse_schedule_phrase) and normalizes into one of the three forms.

        `script` jobs run a shell command instead of the model and are
        only creatable with `allow_script=True` — the CLI passes True,
        the `schedule_job` tool never does.
        """
        self._reload_if_changed()
        name = name.strip()
        task = task.strip()
        script = script.strip()
        if not name:
            raise JobError("У задания должно быть имя (--name)")
        if script and not allow_script:
            raise JobError(
                "Задания-скрипты создаёт только владелец через CLI (reeve jobs add --script); "
                "агенту доступны только задания с промптом."
            )
        if bool(task) == bool(script):
            raise JobError("Задайте ровно одно содержание: --task (промпт модели) или --script (команда shell)")
        if schedule.strip():
            if cron.strip() or every_minutes > 0 or run_at.strip():
                raise JobError("Передайте или schedule, или конкретную форму (--cron/--every-minutes/--at), не всё сразу")
            normalized = parse_schedule_phrase(schedule)
            cron = str(normalized.get("cron", ""))
            every_minutes = int(normalized.get("every_minutes", 0))
            run_at = str(normalized.get("run_at", ""))
        forms = [bool(cron.strip()), every_minutes > 0, bool(run_at.strip())]
        if sum(forms) != 1:
            raise JobError(
                "Задайте ровно одну форму расписания: --cron, --every-minutes, --at или --schedule"
            )
        moment = datetime.now().astimezone().replace(tzinfo=None)
        first_run: datetime
        if cron.strip():
            first_run = _cron_next(cron, moment, timezone.strip())
        elif every_minutes > 0:
            if every_minutes > _MAX_INTERVAL_MINUTES:
                raise JobError(f"Интервал слишком велик (максимум {_MAX_INTERVAL_MINUTES} минут)")
            first_run = moment + timedelta(minutes=every_minutes)
        else:
            target = parse_moment(run_at)
            if target <= moment:
                raise JobError("Момент однократного запуска уже в прошлом")
            first_run = target
        if self.get(name) is not None:
            raise JobError(f"Задание с именем «{name}» уже существует")
        catch_up = catch_up.strip()
        if catch_up not in ("", "collapse", "skip"):
            raise JobError("catch_up — пусто (догонять одним запуском), «collapse» или «skip»")
        timezone = timezone.strip()
        if timezone:
            _zone(timezone)  # a typo must refuse at creation, not at the tick
            if not cron.strip():
                raise JobError("timezone применяется только к cron-расписаниям")
        job = Job(
            id=uuid.uuid4().hex[:8],
            name=name,
            cron=cron.strip(),
            task=task,
            workdir=str(Path(workdir).expanduser().resolve()),
            enabled=enabled,
            created_at=_now_iso(),
            next_run_at=first_run.strftime(_TIME_FORMAT),
            interval_minutes=every_minutes if every_minutes > 0 else 0,
            run_at=first_run.strftime(_TIME_FORMAT) if run_at.strip() else "",
            script=script,
            model=model.strip(),
            context_from=context_from.strip(),
            catch_up=catch_up,
            timezone=timezone,
        )
        self._jobs.append(job)
        self._save()
        return job

    def set_enabled(self, key: str, enabled: bool) -> Job:
        self._reload_if_changed()
        job = self._require(key)
        job.enabled = enabled
        self._save()
        return job

    def remove(self, key: str) -> Job:
        self._reload_if_changed()
        job = self._require(key)
        self._jobs = [item for item in self._jobs if item.id != job.id]
        self._save()
        return job

    def due(self, now: datetime) -> list[Job]:
        """Enabled jobs whose moment has arrived.

        A job with an armed re-run is due only at that moment: its regular
        slot waits behind it (a one-shot would otherwise re-fire on every
        tick while the re-run is pending).
        """
        self._reload_if_changed()
        result = []
        for job in self._jobs:
            if not job.enabled:
                continue
            moment = _parse_moment(job.retry_at or job.next_run_at)
            if moment is not None and moment <= now:
                result.append(job)
        return result

    def mark_result(
        self,
        job_id: str,
        *,
        status: str,
        error: str = "",
        session_id: str = "",
        next_run_at: datetime | None = None,
    ) -> Job:
        """Record a finished attempt. It clears an armed re-run: a result
        is final for this slot unless `arm_retry` says otherwise."""
        self._reload_if_changed()
        job = self._require(job_id)
        job.last_run_at = _now_iso()
        job.last_status = status
        job.last_error = error
        job.last_session_id = session_id
        job.retry_at = ""
        job.retry_count = 0
        if next_run_at is not None:
            job.next_run_at = next_run_at.strftime(_TIME_FORMAT)
        self._save()
        return job

    def mark_running(self, job_id: str, *, next_run_at: datetime) -> Job:
        """A run started — on disk at once.

        With the result written only at the end, a run that died with its
        process left nothing behind: the job looked healthy, its slot was
        silently lost. `running` on the row is what `reap_interrupted`
        reads. The re-run this attempt consumes is cleared here; the count
        of re-runs taken stays for the runner's next decision.
        """
        self._reload_if_changed()
        job = self._require(job_id)
        job.last_run_at = _now_iso()
        job.last_status = STATUS_RUNNING
        job.last_error = ""
        job.retry_at = ""
        job.next_run_at = next_run_at.strftime(_TIME_FORMAT)
        self._save()
        return job

    def arm_retry(self, job_id: str, *, when: datetime, error: str,
                  next_run_at: datetime) -> Job:
        """A transient failure that ran no tool: a re-run at `when`.

        The job is due only at that moment (see `due`), and the attempt
        that consumes the re-run counts it (`retry_count`).
        """
        self._reload_if_changed()
        job = self._require(job_id)
        job.last_status = STATUS_RETRYING
        job.last_error = error
        job.retry_at = when.strftime(_TIME_FORMAT)
        job.retry_count += 1
        job.next_run_at = next_run_at.strftime(_TIME_FORMAT)
        self._save()
        return job

    def reap_interrupted(self, running: set[str] | None = None) -> list[Job]:
        """Runs left behind by a dead scheduler.

        The caller holds the jobs lock, so no other scheduler is mid-pass:
        a job still marked `running` that is not running in the caller's
        own set was abandoned when its process died. Its outcome is
        unknown, so it is not re-run — the attempt is recorded as
        interrupted and the next regular moment stands.
        """
        self._reload_if_changed()
        alive = running or set()
        reaped = [job for job in self._jobs
                  if job.last_status == STATUS_RUNNING and job.id not in alive]
        if not reaped:
            return []
        for job in reaped:
            job.last_status = STATUS_INTERRUPTED
            job.last_error = (
                "запуск прерван: планировщик завершился до окончания, результат неизвестен"
            )
            job.retry_at = ""
            if job_kind(job) == "once":
                # Its moment is already past: left enabled it would fire a
                # second time on the next tick. A one-shot fires once.
                job.enabled = False
        self._save()
        return reaped

    def reschedule(self, job_id: str) -> Job:
        """Recompute next_run_at from now (e.g. after enabling).

        A one-shot keeps its fixed moment: if it passed while the job was
        off, enabling it makes the job immediately due — the run fires
        once, then the job is disabled again by the runner.
        """
        job = self._require(job_id)
        if job_kind(job) == "once":
            return job
        moment = datetime.now().astimezone().replace(tzinfo=None)
        job.next_run_at = next_moment(job, moment).strftime(_TIME_FORMAT)
        self._save()
        return job

    # ------------------------------------------------------------ internals

    def _require(self, key: str) -> Job:
        job = self.get(key)
        if job is None:
            raise JobError(f"Задание «{key}» не найдено")
        return job

    def proposals(self) -> list[dict]:
        """Model-proposed jobs awaiting the owner's approval."""
        self._reload_if_changed()
        return sorted(self._proposals, key=lambda p: p.get("created_at", ""))

    def add_proposal(
        self,
        *,
        name: str,
        task: str = "",
        workdir: str | Path,
        cron: str = "",
        every_minutes: int = 0,
        run_at: str = "",
        schedule: str = "",
        model: str = "",
        context_from: str = "",
        timezone: str = "",
    ) -> dict:
        """Park a model-proposed job for the owner's approval.

        Light validation only (the schedule phrase normalizes at
        approval time): the name must be unique across jobs AND
        proposals, and exactly one schedule form must be present.
        """
        self._reload_if_changed()
        name = str(name).strip()
        if not name:
            raise JobError("У предложения должно быть имя")
        if any(p.get("name") == name for p in self._proposals):
            raise JobError(f"Предложение с именем «{name}» уже существует")
        if self.get(name) is not None:
            raise JobError(f"Задание с именем «{name}» уже существует")
        forms = [
            bool(str(cron).strip()),
            int(every_minutes or 0) > 0,
            bool(str(run_at).strip()),
            bool(str(schedule).strip()),
        ]
        if sum(forms) != 1:
            raise JobError("Ровно одна форма расписания: cron, every_minutes, run_at или schedule")
        if str(run_at).strip():
            try:
                target = parse_moment(str(run_at).strip())
                moment = datetime.now().astimezone().replace(tzinfo=None)
                if target <= moment:
                    raise JobError("Момент однократного запуска уже в прошлом")
            except JobError:
                raise
            except ValueError:
                pass  # unparseable — the full check happens at approval
        proposal = {
            "id": uuid.uuid4().hex[:8],
            "created_at": datetime.now().astimezone().strftime(_TIME_FORMAT),
            "name": name,
            "task": str(task).strip(),
            "workdir": str(workdir),
            "cron": str(cron).strip(),
            "every_minutes": int(every_minutes or 0),
            "run_at": str(run_at).strip(),
            "schedule": str(schedule).strip(),
            "model": str(model).strip(),
            "context_from": str(context_from).strip(),
            "timezone": str(timezone).strip(),
        }
        self._proposals.append(proposal)
        self._save()
        return proposal

    def approve_proposal(self, proposal_id: str) -> Job:
        """Convert a proposal into a real job (full validation at this
        moment — the schedule phrase normalizes here)."""
        self._reload_if_changed()
        index = next((i for i, p in enumerate(self._proposals) if p.get("id") == proposal_id), None)
        if index is None:
            raise JobError(f"Предложение «{proposal_id}» не найдено")
        p = self._proposals[index]
        kwargs = {
            key: p[key]
            for key in ("name", "task", "workdir", "cron", "every_minutes", "run_at",
                        "schedule", "model", "context_from", "timezone")
            if p.get(key)
        }
        job = self.add(**kwargs)
        self._proposals.pop(index)
        self._save()
        return job

    def reject_proposal(self, proposal_id: str) -> dict:
        self._reload_if_changed()
        index = next((i for i, p in enumerate(self._proposals) if p.get("id") == proposal_id), None)
        if index is None:
            raise JobError(f"Предложение «{proposal_id}» не найдено")
        removed = self._proposals.pop(index)
        self._save()
        return removed

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # A broken store must not silently disappear: refuse to touch it.
            raise JobError(
                f"Не удалось прочитать {self._path} — файл повреждён? "
                "Исправьте или удалите его вручную."
            )
        self._remember_mtime()
        # Unknown keys (a newer store version) are ignored — forward compatibility.
        known = {f.name for f in dataclass_fields(Job)}
        self._jobs = [
            Job(**{key: value for key, value in item.items() if key in known})
            for item in data.get("jobs", [])
        ]
        ledger = data.get("ledger", [])
        self._ledger = [row for row in ledger if isinstance(row, dict)][-self._LEDGER_CAP:]
        self._proposals = [row for row in data.get("proposals", []) if isinstance(row, dict)]

    def _save(self) -> None:
        payload = {
            "jobs": [asdict(job) for job in self._jobs],
            "ledger": self._ledger[-self._LEDGER_CAP:],
            "proposals": self._proposals,
        }
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)  # atomic on POSIX and Windows
        self._remember_mtime()

    # -------------------------------------------------- external writers

    def _remember_mtime(self) -> None:
        try:
            self._mtime = self._path.stat().st_mtime_ns
        except OSError:
            self._mtime = -1.0

    def _reload_if_changed(self) -> None:
        """Pick up writes from other JobStore instances.

        Serve RPC (desktop approval), the schedule tool and the CLI each
        hold their own instance over the same file; a long-lived scheduler
        would otherwise miss their jobs until restart. A failed re-read
        keeps the last good in-memory state — the tick must survive.
        """
        try:
            mtime = self._path.stat().st_mtime_ns
        except OSError:
            return
        if mtime != self._mtime:
            try:
                self._load()
            except JobError:
                pass
