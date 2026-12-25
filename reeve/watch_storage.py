"""`reeve watch-storage`: forensic watcher over the state-home side files.

Logs every create/delete/rename of reeve.sqlite3-wal/-shm with a
snapshot of the processes holding them open at that moment. This is
how the intermittent "side files replaced under a live serve" wedges
get attributed: the event names the moment, the holder snapshot names
who was around. stdlib only (ctypes inotify — no inotifywait needed).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import struct
import time
from datetime import datetime
from pathlib import Path

_IN_ACCESS = 0x1
_IN_MODIFY = 0x2
_IN_ATTRIB = 0x4
_IN_CLOSE_WRITE = 0x8
_IN_CLOSE_NOWRITE = 0x10
_IN_OPEN = 0x20
_IN_MOVED_FROM = 0x40
_IN_MOVED_TO = 0x80
_IN_CREATE = 0x100
_IN_DELETE = 0x200
_IN_ISDIR = 0x40000000

_EVENTS = {
    _IN_CREATE: "create",
    _IN_DELETE: "delete",
    _IN_MOVED_FROM: "moved-from",
    _IN_MOVED_TO: "moved-to",
    _IN_CLOSE_WRITE: "close-write",
    _IN_ATTRIB: "attrib",
}
_INTEREST = (_IN_CREATE | _IN_DELETE | _IN_MOVED_FROM | _IN_MOVED_TO
             | _IN_CLOSE_WRITE | _IN_ATTRIB)

_NAMELEN = 16


def holders() -> list[str]:
    """Every pid:fd holding a reeve.sqlite3 side file right now."""
    out: list[str] = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if "reeve.sqlite3" in target:
                    mark = "DEL" if "deleted" in target else "live"
                    tail = "wal" if target.endswith("-wal") else ("shm" if target.endswith("-shm") else "db")
                    out.append(f"{pid}:{fd}:{tail}:{mark}")
        except OSError:
            continue
    return out


def watch(state_dir: Path, duration: float) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(0)
    if fd < 0:
        raise OSError("inotify_init не удался")
    wd = libc.inotify_add_watch(fd, str(state_dir).encode(), _INTEREST)
    if wd < 0:
        raise OSError(f"inotify_add_watch не удался: {state_dir}")
    print(f"наблюдаю {state_dir} ({duration} с) — Ctrl+C — стоп", flush=True)
    import select as _select

    deadline = time.monotonic() + duration
    buf = b""
    while time.monotonic() < deadline:
        readable, _, _ = _select.select([fd], [], [], 0.5)
        if not readable:
            continue
        try:
            chunk = os.read(fd, 65536)
        except InterruptedError:
            continue
        if not chunk:
            break
        buf += chunk
        while len(buf) >= _NAMELEN + 16:
            wd_, mask, _cookie, name_len = struct.unpack_from("iIII", buf)
            name = buf[16:16 + name_len].split(b"\x00")[0].decode("utf-8", "replace")
            buf = buf[16 + name_len:]
            if not any(mask & bit for bit in _EVENTS):
                continue
            kinds = "|".join(label for bit, label in _EVENTS.items() if mask & bit)
            snap = holders()
            line = (f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]} {name} {kinds} "
                    f"holders[{len(snap)}]: {' '.join(snap[:6])}")
            print(line, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Слежение за сайд-файлами базы (-wal/-shm): события и держатели")
    parser.add_argument("--duration", type=float, default=0.0,
                        help="Секунд наблюдения (0 — до Ctrl+C)")
    parser.add_argument("--state-dir", default="", help="Каталог состояния (по умолчанию — из конфига)")
    args = parser.parse_args()

    if args.state_dir:
        state_dir = Path(args.state_dir)
    else:
        from reeve.config import load_settings

        state_dir = load_settings().resolve_storage_path().parent
    watch(state_dir, max(1.0, float(args.duration)))


if __name__ == "__main__":
    main()
