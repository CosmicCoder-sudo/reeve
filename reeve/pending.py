"""Staged memory writes from unattended modes: the owner reviews them later.

The guard refuses actions that need the owner's confirmation — and in
unattended modes (run -z, schedule) nobody is there to confirm, so jobs
could never update long-term memory at all. Staging is the third way
(idea borrowed from a bigger engine's pending writes): the write is NOT
applied — it lands as a JSON record with a unified diff against the
current file, and only the owner's review (CLI or Telegram buttons)
applies or discards it. This is not a guard bypass: real memory files
change only by the owner's decision, and in interactive mode the guard
still asks as before.
"""

from __future__ import annotations

import difflib
import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from reeve.config import default_storage_path
from reeve.tools.memory import MEMORY_FILENAME, USER_FILENAME, memory_file

_KNOWN_FILES = {MEMORY_FILENAME, USER_FILENAME}


class PendingError(ValueError):
    """Unknown staged write or a broken record."""


def default_pending_dir() -> Path:
    """Staged writes live next to the SQLite database."""
    return default_storage_path().parent / "pending" / "memory"


@dataclass(frozen=True)
class PendingWrite:
    """One staged memory update waiting for the owner's decision."""

    id: str
    file: str        # "MEMORY.md" | "USER.md"
    content: str     # the full new content — applied verbatim on approval
    diff: str        # unified diff vs the current file ("" for a new file)
    mode: str        # guard mode of the session that staged it
    session_id: str
    created_at: str


class PendingStore:
    """JSON records under one folder; atomic writes, review by the owner."""

    def __init__(self, memory_dir: Path, base: Path | None = None) -> None:
        self._memory_dir = memory_dir
        self._dir = base or default_pending_dir()
        self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def dir(self) -> Path:
        return self._dir

    # ------------------------------------------------------------ public API

    def stage(
        self, which: str, content: str, *, mode: str, session_id: str = ""
    ) -> PendingWrite:
        """Stage one memory update; nothing is written to the memory file."""
        path = memory_file(self._memory_dir, which)  # validates `which`
        try:
            current = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            current = ""
        diff = "\n".join(
            difflib.unified_diff(
                current.splitlines(),
                content.splitlines(),
                fromfile=f"текущий {path.name}",
                tofile=f"предложено ({path.name})",
                lineterm="",
            )
        ) if current else ""  # no current file → the whole content is new
        write = PendingWrite(
            id=uuid.uuid4().hex[:8],
            file=path.name,
            content=content,
            diff=diff,
            mode=mode,
            session_id=session_id,
            created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        self._save(write)
        return write

    def list(self) -> list[PendingWrite]:
        """All staged writes, oldest first."""
        writes = [self._load(p) for p in sorted(self._dir.glob("*.json"))]
        return [w for w in writes if w is not None]

    def get(self, write_id: str) -> PendingWrite | None:
        return self._load(self._dir / f"{write_id}.json")

    def approve(self, write_id: str) -> PendingWrite:
        """Apply the staged content to the memory file; remove the record.

        The previous file goes to .bak first (same convention as the
        memory store's own snapshots): a ✓ pressed on the wrong card
        must stay recoverable."""
        write = self._require(write_id)
        target = self._memory_dir / write.file
        if write.file not in _KNOWN_FILES or target.parent.resolve() != self._memory_dir.resolve():
            raise PendingError(f"Запись {write_id} указывает на посторонний файл")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.with_suffix(target.suffix + ".bak").write_bytes(target.read_bytes())
        except OSError:
            pass  # nothing to snapshot yet (a first write) — apply anyway
        target.write_text(write.content, encoding="utf-8")
        self._discard(write_id)
        return write

    def deny(self, write_id: str) -> PendingWrite:
        """Discard the staged write; the memory file stays untouched."""
        write = self._require(write_id)
        self._discard(write_id)
        return write

    # ------------------------------------------------------------ internals

    def _require(self, write_id: str) -> PendingWrite:
        write = self.get(write_id)
        if write is None:
            raise PendingError(f"Отложенная запись «{write_id}» не найдена")
        return write

    def _save(self, write: PendingWrite) -> None:
        tmp = self._dir / f".{write.id}.tmp"
        tmp.write_text(
            json.dumps(asdict(write), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._dir / f"{write.id}.json")  # atomic on POSIX and Windows

    def _discard(self, write_id: str) -> None:
        path = self._dir / f"{write_id}.json"
        path.unlink(missing_ok=True)
        path.with_suffix(".tmp").unlink(missing_ok=True)

    def _load(self, path: Path) -> PendingWrite | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return PendingWrite(
                id=data["id"],
                file=data["file"],
                content=data["content"],
                diff=data.get("diff", ""),
                mode=data.get("mode", ""),
                session_id=data.get("session_id", ""),
                created_at=data.get("created_at", ""),
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError):
            # A broken record is reported as absent — the owner reviews what
            # parses; the corrupt file stays on disk for inspection.
            return None
