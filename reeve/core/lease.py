"""Per-session turn lease: one turn per session across processes.

The scheduler daemon, the Telegram gateway and a CLI chat may all target
the same session id; without a lease two turns would interleave writes
into one transcript. An flock on `leases/<session_id>.lock` (next to the
SQLite database) arbitrates: the first caller holds it for the whole
turn, the others get an honest "session busy" result instead of racing.
On Windows (no fcntl) the lease is a no-op — single process assumed,
exactly like the scheduler's jobs lock.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # Windows: no flock; a single process is assumed
    fcntl = None  # type: ignore[assignment]


def _lease_path(storage_dir: Path, session_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)
    return Path(storage_dir) / "leases" / f"{safe}.lock"


@contextmanager
def session_lease(storage_dir: Path, session_id: str) -> Iterator[bool]:
    """Try to take the session's turn lease; yields False when busy.

    The lock file outlives the lease (crash-safe: the OS releases the
    flock when the process dies). Never raises for filesystem trouble —
    an uncreatable leases dir degrades to "lease acquired" so a broken
    environment cannot wedge every turn.
    """
    if fcntl is None or not session_id:
        yield True
        return
    path = _lease_path(storage_dir, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR)
    except OSError:
        yield True
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)  # closing the descriptor releases the flock
