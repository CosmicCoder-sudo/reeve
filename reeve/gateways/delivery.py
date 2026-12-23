"""Delivery ledger: final replies survive a restart.

Every final answer (a chat turn's text, a job's result, a proactive
follow-up) is ledgered BEFORE the send: `pending → attempting →
delivered | failed | abandoned`. A crash between generation and the
Telegram ACK means the row is left `attempting` (or `pending`) — the
boot sweep re-arms it, and the delivery worker redelivers with an honest
duplicate marker. Ambiguous sends (the client raised after the request
may have landed) never finalize as delivered. The store is one JSON
file next to jobs.json; writes are atomic (temp + rename), like every
other reeve store.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, fields as dataclass_fields
from datetime import datetime, timedelta
from pathlib import Path

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
_MAX_ATTEMPTS = 3
_ROW_TTL = timedelta(hours=24)
# Redelivery backoff after a failed attempt.
_RETRY_DELAYS = (30, 120)
_MAX_ROWS = 500


class DeliveryError(ValueError):
    pass


@dataclass
class DeliveryRow:
    id: str
    chat_id: int
    text: str
    status: str  # pending | attempting | delivered | failed | abandoned
    attempts: int = 0
    owner_pid: int = 0
    created_at: str = ""
    updated_at: str = ""
    retry_not_before: str = ""  # empty = now
    # "" | "restart" | "flood" — honest duplicate marker for redeliveries.
    marker: str = ""


def _now() -> datetime:
    # Naive local time everywhere: row stamps carry no offset, so every
    # comparison in this module stays consistent.
    return datetime.now()


def _fmt(moment: datetime) -> str:
    return moment.strftime(_TIME_FORMAT)


def _parse(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, _TIME_FORMAT)
    except ValueError:
        return None


def process_alive(pid: int) -> bool:
    """Is this pid a live (non-zombie) process? Conservative on odd inputs:
    an unreadable /proc entry counts as alive so a row is not stolen from
    an owner we cannot judge. Zombies count as dead."""
    if pid <= 0:
        return False
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            stat = handle.read()
    except OSError:
        return False  # no such process
    # The comm field may contain spaces; everything after the last ')' is fixed.
    after = stat.rpartition(b")")[2].split()
    if len(after) < 3:
        return True
    return after[0] != b"Z"  # state field: Z = zombie = dead for our purposes


class DeliveryLedger:
    """All undelivered/attempted replies of this bot; loads lazily, saves atomically."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._rows: list[DeliveryRow] = []
        self._load()

    # ------------------------------------------------------------ public API

    def enqueue(self, chat_id: int, text: str, *, marker: str = "") -> DeliveryRow:
        moment = _now()
        row = DeliveryRow(
            id=uuid.uuid4().hex[:8],
            chat_id=int(chat_id),
            text=text,
            status="pending",
            attempts=0,
            owner_pid=os.getpid(),
            created_at=_fmt(moment),
            updated_at=_fmt(moment),
            marker=marker,
        )
        self._rows.append(row)
        self._save()
        return row

    def claim(self, row_id: str, *, by_pid: int | None = None) -> bool:
        """pending/failed → attempting (CAS: an in-flight row cannot be
        claimed twice; a failed row re-arms for the retry attempt)."""
        row = self._require(row_id)
        if row.status not in ("pending", "failed"):
            return False
        row.status = "attempting"
        row.attempts += 1
        row.owner_pid = os.getpid() if by_pid is None else by_pid
        row.updated_at = _fmt(_now())
        row.retry_not_before = ""
        self._save()
        return True

    def mark_delivered(self, row_id: str) -> None:
        row = self._require(row_id)
        row.status = "delivered"
        row.updated_at = _fmt(_now())
        row.retry_not_before = ""
        self._save()

    def mark_failed(self, row_id: str, *, retry_not_before: datetime | None = None) -> None:
        """attempting → failed (retry scheduled) or abandoned (cap reached)."""
        row = self._require(row_id)
        if row.attempts >= _MAX_ATTEMPTS:
            row.status = "abandoned"
        else:
            row.status = "failed"
            delay = _RETRY_DELAYS[min(row.attempts - 1, len(_RETRY_DELAYS) - 1)]
            moment = retry_not_before or _now() + timedelta(seconds=delay)
            row.retry_not_before = _fmt(moment)
        row.updated_at = _fmt(_now())
        self._save()

    def recover_stale(self) -> list[DeliveryRow]:
        """Boot sweep: pending/attempting rows owned by dead processes re-arm
        as pending with the restart marker; TTL-expired rows are dropped.
        Returns the rows now owed to the owner."""
        now = datetime.now()  # naive: row stamps are stored without an offset
        changed = False
        owed: list[DeliveryRow] = []
        keep: list[DeliveryRow] = []
        for row in self._rows:
            created = _parse(row.created_at)
            if created is not None and now - created > _ROW_TTL:
                changed = True
                continue  # too old to be worth redelivering
            if row.status in ("delivered", "abandoned"):
                keep.append(row)
                continue
            if row.status == "failed":
                keep.append(row)
                owed.append(row)
                continue
            # pending / attempting: owned by a live process → leave alone;
            # owned by a dead one → this boot owes the message.
            if process_alive(row.owner_pid) and row.owner_pid != os.getpid():
                keep.append(row)
                continue
            row.status = "pending"
            row.owner_pid = 0
            row.retry_not_before = ""
            if row.marker == "":
                row.marker = "restart"
            row.updated_at = _fmt(now)
            changed = True
            keep.append(row)
            owed.append(row)
        self._rows = keep[-_MAX_ROWS:]
        if changed or len(keep) != len(self._rows):
            self._save()
        return owed

    def due(self, now: datetime | None = None) -> list[DeliveryRow]:
        """Pending and failed rows whose retry moment has arrived."""
        now = now or _now()
        result: list[DeliveryRow] = []
        for row in self._rows:
            if row.status == "pending":
                result.append(row)
            elif row.status == "failed":
                moment = _parse(row.retry_not_before)
                if moment is None or moment <= now:
                    result.append(row)
        return result

    def all(self) -> list[DeliveryRow]:
        return sorted(self._rows, key=lambda row: row.created_at)

    def get(self, row_id: str) -> DeliveryRow | None:
        for row in self._rows:
            if row.id == row_id:
                return row
        return None

    # ------------------------------------------------------------ internals

    def _require(self, row_id: str) -> DeliveryRow:
        row = self.get(row_id)
        if row is None:
            raise DeliveryError(f"Запись доставки «{row_id}» не найдена")
        return row

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        known = {f.name for f in dataclass_fields(DeliveryRow)}
        self._rows = [
            DeliveryRow(**{key: value for key, value in item.items() if key in known})
            for item in data.get("deliveries", [])
        ][-_MAX_ROWS:]

    def _save(self) -> None:
        payload = {"deliveries": [asdict(row) for row in self._rows]}
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)  # atomic on POSIX and Windows
        except OSError:
            pass  # bookkeeping must never kill the daemon


MARKER_TEXT = {
    "restart": "↩ Восстановленный ответ — бот перезапускался, возможен повтор:\n",
    "flood": "↩ Восстановленный ответ — задержался из-за лимита Telegram:\n",
}


def marked_text(row: DeliveryRow) -> str:
    """The text to send for this row (marker prefix when redelivered)."""
    marker = MARKER_TEXT.get(row.marker, "")
    return f"{marker}{row.text}" if marker else row.text
