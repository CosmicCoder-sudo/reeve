"""JSON job store: CRUD, atomic writes, due queries.

Jobs live in a single `jobs.json` (default: next to the SQLite database,
path overridable in `[scheduler]`). Writes are atomic (temp file + rename)
so a crash never leaves a half-written store. `next_run_at` lives on the
job — that is what makes missed occurrences at-most-once: after downtime
the job runs once (catch-up), not once per missed occurrence.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, fields as dataclass_fields
from datetime import datetime
from pathlib import Path

from reeve.config import default_storage_path
from reeve.scheduler.cron import next_run, parse_cron

_TIME_FORMAT = "%Y-%m-%dT%H:%M"


class JobError(ValueError):
    """Invalid job data (bad cron, duplicate name, unknown key)."""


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
    last_status: str = ""  # ok | error | skipped_running
    last_error: str = ""
    last_session_id: str = ""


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


class JobStore:
    """All jobs of this machine; loads lazily, saves atomically."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path).expanduser() if path else default_jobs_path()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._jobs: list[Job] = []
        self._load()

    # ------------------------------------------------------------ public API

    @property
    def path(self) -> Path:
        return self._path

    def all(self) -> list[Job]:
        return sorted(self._jobs, key=lambda job: job.name)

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
        cron: str,
        task: str,
        workdir: str | Path,
        enabled: bool = True,
    ) -> Job:
        name = name.strip()
        task = task.strip()
        if not name:
            raise JobError("У задания должно быть имя (--name)")
        if not task:
            raise JobError("У задания должна быть задача (--task)")
        try:
            expr = parse_cron(cron)
        except ValueError as exc:
            raise JobError(str(exc)) from exc
        if self.get(name) is not None:
            raise JobError(f"Задание с именем «{name}» уже существует")
        moment = datetime.now().astimezone().replace(tzinfo=None)
        job = Job(
            id=uuid.uuid4().hex[:8],
            name=name,
            cron=cron.strip(),
            task=task,
            workdir=str(Path(workdir).expanduser().resolve()),
            enabled=enabled,
            created_at=_now_iso(),
            next_run_at=next_run(expr, moment).strftime(_TIME_FORMAT),
        )
        self._jobs.append(job)
        self._save()
        return job

    def set_enabled(self, key: str, enabled: bool) -> Job:
        job = self._require(key)
        job.enabled = enabled
        self._save()
        return job

    def remove(self, key: str) -> Job:
        job = self._require(key)
        self._jobs = [item for item in self._jobs if item.id != job.id]
        self._save()
        return job

    def due(self, now: datetime) -> list[Job]:
        """Enabled jobs whose next_run_at has arrived."""
        result = []
        for job in self._jobs:
            if not job.enabled:
                continue
            moment = _parse_moment(job.next_run_at)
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
        job = self._require(job_id)
        job.last_run_at = _now_iso()
        job.last_status = status
        job.last_error = error
        job.last_session_id = session_id
        if next_run_at is not None:
            job.next_run_at = next_run_at.strftime(_TIME_FORMAT)
        self._save()
        return job

    def reschedule(self, job_id: str) -> Job:
        """Recompute next_run_at from now (e.g. after enabling)."""
        job = self._require(job_id)
        expr = parse_cron(job.cron)
        moment = datetime.now().astimezone().replace(tzinfo=None)
        job.next_run_at = next_run(expr, moment).strftime(_TIME_FORMAT)
        self._save()
        return job

    # ------------------------------------------------------------ internals

    def _require(self, key: str) -> Job:
        job = self.get(key)
        if job is None:
            raise JobError(f"Задание «{key}» не найдено")
        return job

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
        # Unknown keys (a newer store version) are ignored — forward compatibility.
        known = {f.name for f in dataclass_fields(Job)}
        self._jobs = [
            Job(**{key: value for key, value in item.items() if key in known})
            for item in data.get("jobs", [])
        ]

    def _save(self) -> None:
        payload = {"jobs": [asdict(job) for job in self._jobs]}
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)  # atomic on POSIX and Windows
