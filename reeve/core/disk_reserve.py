"""Disk-full emergency reserve: the last write still lands.

A full disk is exactly when an autonomous agent most needs to record
what happened — and exactly when writes fail. A pre-allocated reserve
file of REAL bytes sits next to the database; `append_spill` (the
rescue path for records the database refused) deletes it on ENOSPC —
unlink works on a full disk — and retries once, so the failure record
lands. `rearm_reserve` restores the file once real headroom returns.

Details that matter on real filesystems: the bytes are random (a
compressing filesystem shrinks an all-zero file to nothing); arming is
gated on ample free space; and `probe_can_write` tests fullness by
writing a real block — statvfs lies on quota'd and snapshotting
filesystems, where "deleting the reserve freed nothing" is the truth
the agent must hear.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

RESERVE_BYTES = 64 * 1024
RESERVE_FILENAME = ".disk_reserve"
_PROBE_BLOCK = 4096


def reserve_path(storage_dir: Path) -> Path:
    return Path(storage_dir) / RESERVE_FILENAME


def ensure_reserve(storage_dir: Path, *, size: int = RESERVE_BYTES) -> bool:
    """Pre-allocate the reserve file; True when present after the call.

    Random bytes: a filesystem that compresses transparently (btrfs/zfs)
    would store an all-zero reserve for free — the "reserve" would
    reserve nothing. Arming is skipped unless ~16× the size is free,
    so the reserve itself never triggers the failure it guards against.
    """
    path = reserve_path(storage_dir)
    try:
        if path.exists() and path.stat().st_size >= size:
            return True
        if not _ample_space(storage_dir, size * 16):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as fh:
            fh.write(os.urandom(size))
        return True
    except OSError:
        return False  # already full or unwritable: nothing to reserve


def _ample_space(storage_dir: Path, needed: int) -> bool:
    try:
        usage = os.statvfs(str(storage_dir))
        return usage.f_bavail * usage.f_frsize >= needed
    except OSError:
        return False  # cannot judge — fail closed, do not arm


def probe_can_write(storage_dir: Path) -> bool:
    """Is the filesystem writable RIGHT NOW? Tested with a real 4 KiB
    write — statvfs reports free space that quotas and snapshots do not
    honor (a quota'd volume shows the whole disk's headroom)."""
    return probe_write_errno(storage_dir) is None


def probe_write_errno(storage_dir: Path) -> int | None:
    """The errno a real 4 KiB write fails with, or None when it succeeds.

    probe_can_write() answers the yes/no question the runtime needs;
    diagnostics want to name the failure: ENOSPC/EDQUOT deserve their own
    words, any other errno is a different repair entirely."""
    probe = Path(storage_dir) / ".write_probe"
    try:
        with probe.open("wb") as fh:
            fh.write(os.urandom(_PROBE_BLOCK))
        return None
    except OSError as exc:
        return exc.errno
    finally:
        probe.unlink(missing_ok=True)


def release_reserve(storage_dir: Path) -> bool:
    """Unlink the reserve on a full disk; True when space was freed."""
    try:
        reserve_path(storage_dir).unlink(missing_ok=True)
    except OSError:
        return False
    return True


def rearm_reserve(storage_dir: Path, *, size: int = RESERVE_BYTES) -> bool:
    """Restore the reserve once real headroom returns — judged by an
    actual write probe, not statvfs numbers."""
    if not probe_can_write(storage_dir):
        return False
    return ensure_reserve(storage_dir, size=size)


def is_disk_full(exc: BaseException) -> bool:
    """Does this exception look like ENOSPC/EDQUOT?"""
    if isinstance(exc, OSError):
        return exc.errno in (errno.ENOSPC, errno.EDQUOT)
    message = str(exc).lower()
    return "no space left" in message or "disk quota" in message
