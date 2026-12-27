"""Per-job durable notepad: cursors and watermarks carried across runs.

A scheduled job that watches for "what's new since last time" needs a
place to remember where it stopped. The notepad is a tiny KV store
keyed by job name, saved next to the job store and injected into every
run's prompt, so the job starts knowing its own state. Writes go through
the CLI (`reeve jobs notepad …`) — the model calls it via the terminal
tool; no model tool is added.

Caps are a documented contract: an oversized key or value raises
`NotepadError` and leaves the file untouched — a broken run must not
destroy the cursor it was supposed to advance.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

MAX_KEY_CHARS = 128
MAX_VALUE_BYTES = 16 * 1024
MAX_JOB_TOTAL_BYTES = 64 * 1024

_lock = threading.RLock()


class NotepadError(ValueError):
    """A write the caps refuse (the file stays as it was)."""


def notepad_path_for(store_path: Path) -> Path:
    """`jobs.notepad.json` next to the job store."""
    return store_path.with_name("jobs.notepad.json")


class JobNotepad:
    """KV notes per job name over one JSON file (atomic save, one lock per process)."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------- reading

    def notes(self, job_name: str) -> dict[str, str]:
        """The notes of one job (an empty dict when there are none)."""
        with _lock:
            return dict(self._all().get(job_name, {}))

    def _all(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            job: {str(key): str(value) for key, value in notes.items()}
            for job, notes in data.items()
            if isinstance(notes, dict)
        }

    # ------------------------------------------------------------- writing

    def set(self, job_name: str, key: str, value: str) -> None:
        key, value = str(key), str(value)
        if not key.strip():
            raise NotepadError("Пустой ключ блокнота")
        if len(key) > MAX_KEY_CHARS:
            raise NotepadError(f"Ключ длиннее {MAX_KEY_CHARS} знаков")
        if len(value.encode("utf-8")) > MAX_VALUE_BYTES:
            raise NotepadError(f"Значение больше {MAX_VALUE_BYTES} байт")
        with _lock:
            data = self._all()
            notes = data.get(job_name, {})
            proposed = dict(notes)
            proposed[key] = value
            total = sum(len(k.encode("utf-8")) + len(v.encode("utf-8")) for k, v in proposed.items())
            if total > MAX_JOB_TOTAL_BYTES:
                raise NotepadError(
                    f"Блокнот задания превысил бы {MAX_JOB_TOTAL_BYTES} байт — удалите устаревшие ключи"
                )
            data[job_name] = proposed
            self._save(data)

    def delete(self, job_name: str, key: str) -> bool:
        with _lock:
            data = self._all()
            notes = data.get(job_name, {})
            if key not in notes:
                return False
            del notes[key]
            if notes:
                data[job_name] = notes
            else:
                data.pop(job_name, None)
            self._save(data)
            return True

    def clear(self, job_name: str) -> int:
        """Drop all notes of one job (when the job itself is removed)."""
        with _lock:
            data = self._all()
            removed = len(data.get(job_name, {}))
            if removed:
                data.pop(job_name, None)
                self._save(data)
            return removed

    # -------------------------------------------------------------- saving

    def _save(self, data: dict[str, dict[str, str]]) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)  # atomic on POSIX and Windows


def injection_block(job_name: str, notes: dict[str, str]) -> str:
    """The prompt block a scheduled run opens with: its own state and how to update it."""
    if not notes:
        return (
            "[Блокнот задания] Пока пуст. Долговременные заметки этого задания "
            f"(курсоры, вотермарки) пишутся командой: reeve jobs notepad \"{job_name}\" set ключ значение — "
            "они переживут перезапуски и придут в следующий запуск."
        )
    rows = "\n".join(f"{key}: {value}" for key, value in notes.items())
    return (
        "[Блокнот задания] Долговременные заметки этого задания (курсоры, вотермарки, "
        "что уже сделано):\n"
        f"{rows}\n"
        f"Обновляй их по ходу: reeve jobs notepad \"{job_name}\" set ключ значение "
        "— новые значения попадут в следующий запуск."
    )
