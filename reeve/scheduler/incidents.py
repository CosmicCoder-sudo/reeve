"""Cron incidents: grouped job failures with signature dedup and ack.

A nightly job that breaks at 3am must ping the owner once, not on every
tick. Failures group into incidents keyed by (job_id, normalized error
signature) with a detected → acked lifecycle: an acknowledged incident
stays quiet while the error text keeps matching, and a changed error
opens a new incident. The store is a small JSON file next to jobs.json;
history rows are capped.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, fields as dataclass_fields
from datetime import datetime
from pathlib import Path

_TIME_FORMAT = "%Y-%m-%dT%H:%M"
_MAX_ROWS = 200


def signature(error: str) -> str:
    """Normalized error signature: numbers and ids collapse so a changing
    timestamp in the message does not masquerade as a new incident."""
    lowered = error.lower()[:500]
    # Hex ids first (digit collapse would destroy them), then bare numbers.
    lowered = re.sub(r"\b[0-9a-f]{8}\b", "id", lowered)
    lowered = re.sub(r"\d+", "n", lowered)
    return " ".join(lowered.split())


@dataclass
class Incident:
    id: str
    job_id: str
    signature: str
    error: str  # the latest raw error text
    status: str  # detected | acked
    first_seen_at: str
    last_seen_at: str
    count: int = 1


def default_incidents_path(jobs_path: Path) -> Path:
    return Path(jobs_path).with_name("incidents.json")


class IncidentStore:
    """All incidents of this machine; loads lazily, saves atomically."""

    def __init__(self, jobs_path: str | Path | None = None) -> None:
        self._path = (
            default_incidents_path(Path(jobs_path))
            if jobs_path
            else default_incidents_path(Path("jobs.json"))
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._incidents: list[Incident] = []
        self._load()

    # ------------------------------------------------------------ public API

    def all(self) -> list[Incident]:
        return sorted(self._incidents, key=lambda i: i.last_seen_at, reverse=True)

    def open_count(self) -> int:
        return sum(1 for incident in self._incidents if incident.status == "detected")

    def record_failure(self, job_id: str, error: str, *, now: datetime) -> tuple[Incident, bool]:
        """Book one failure; returns (incident, is_new_or_changed).

        `is_new_or_changed` gates the notification: an open incident with
        the same signature is silent, an acked one with the same signature
        stays silent until the error changes, anything else alerts.
        """
        mark = signature(error)
        moment = now.strftime(_TIME_FORMAT)
        for incident in self._incidents:
            if incident.job_id != job_id or incident.signature != mark:
                continue
            incident.error = error
            incident.last_seen_at = moment
            incident.count += 1
            alert = incident.status == "detected" and incident.count == 1
            self._save()
            return incident, alert
        incident = Incident(
            id=uuid.uuid4().hex[:8],
            job_id=job_id,
            signature=mark,
            error=error,
            status="detected",
            first_seen_at=moment,
            last_seen_at=moment,
        )
        self._incidents.append(incident)
        self._save()
        return incident, True

    def record_success(self, job_id: str, *, now: datetime) -> None:
        """A clean run closes open incidents of that job (detected → done)."""
        moment = now.strftime(_TIME_FORMAT)
        changed = False
        for incident in self._incidents:
            if incident.job_id == job_id and incident.status == "detected":
                incident.status = "acked"  # resolved by a good run
                incident.last_seen_at = moment
                changed = True
        if changed:
            self._save()

    def ack(self, incident_id: str) -> Incident:
        """Owner acknowledged: stay quiet while the signature holds."""
        incident = self._require(incident_id)
        incident.status = "acked"
        self._save()
        return incident

    # ------------------------------------------------------------ internals

    def _require(self, incident_id: str) -> Incident:
        for incident in self._incidents:
            if incident.id == incident_id:
                return incident
        raise ValueError(f"Инцидент «{incident_id}» не найден")

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        known = {f.name for f in dataclass_fields(Incident)}
        self._incidents = [
            Incident(**{key: value for key, value in item.items() if key in known})
            for item in data.get("incidents", [])
        ][: _MAX_ROWS]

    def _save(self) -> None:
        payload = {"incidents": [asdict(i) for i in self._all_capped()]}
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)  # atomic on POSIX and Windows
        except OSError:
            pass  # incident bookkeeping must never kill the daemon

    def _all_capped(self) -> list[Incident]:
        return self._incidents[-_MAX_ROWS:]
