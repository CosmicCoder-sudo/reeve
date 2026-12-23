"""Process identity: PID-reuse safety for kill and adopt decisions.

A pid is not an identity — the kernel recycles pids, and a naive
`kill(pid)` after recycling murders an unrelated user process. The
kernel exposes each process's start time (`/proc/<pid>/stat` field 22,
clock ticks since boot): a spawn records `(pid, start_time)` and every
later kill/adopt re-validates the pair. A recycled pid reports a
different start time and is refused — never signalled.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PidIdentity:
    pid: int
    start_time: str  # kernel field 22, ticks since boot


def kernel_start_time(pid: int) -> str | None:
    """Field 22 of /proc/<pid>/stat; None when the process is gone.

    The comm field may contain spaces and parens — parse everything
    after the LAST ')' and index from there (field 3 is the first entry
    of that tail, so field 22 is tail index 19).
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    tail = stat.rpartition(b")")[2].split()
    if len(tail) < 20:
        return None
    return tail[19].decode("ascii", "replace")


def identity(pid: int) -> PidIdentity | None:
    """The current identity of a live process; None when it is gone."""
    start = kernel_start_time(pid)
    if start is None:
        return None
    return PidIdentity(pid=pid, start_time=start)


def pid_is_ours(pid: int, start_time: str) -> bool:
    """True only when this pid is the SAME live process we recorded —
    a recycled pid reports a different start time and is refused."""
    current = kernel_start_time(pid)
    return current is not None and current == start_time


def is_alive(pid: int) -> bool:
    """A conservative liveness probe: the process exists and is not a
    zombie. Never used for signalling decisions on its own — pair with
    pid_is_ours."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    tail = stat.rpartition(b")")[2].split()
    return bool(tail) and tail[0] != b"Z"
