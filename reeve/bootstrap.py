"""Launch hardening: a safer runtime environment for the CLI entry.

Two portable gems from a bigger engine's bootstrap (the rest of it is
Windows-only or update machinery):

- PATH hygiene: empty entries and cwd-relative entries (".", "./x") are
  dropped from the process PATH — a planted `json.py`-style executable
  in the working folder must not win a PATH lookup when reeve spawns
  helper commands;
- stdio guard: a broken stdout/stderr pipe (systemd/headless starts
  where the journal rotated) must not kill the process with a
  BrokenPipeError traceback on the first print.
"""

from __future__ import annotations

import os
import sys
from typing import Any


def harden_path() -> int:
    """Drop empty and cwd-relative entries from PATH; returns the count.

    Absolute entries (venv bins, /usr/bin) are untouched — only entries
    that would resolve executables from the current directory go away.
    """
    raw = os.environ.get("PATH", "")
    kept: list[str] = []
    dropped = 0
    for entry in raw.split(os.pathsep):
        stripped = entry.strip()
        relative = not os.path.isabs(stripped) and stripped not in ("~",)
        if not stripped or relative:
            dropped += 1
            continue
        kept.append(entry)
    if dropped:
        os.environ["PATH"] = os.pathsep.join(kept)
    return dropped


def install_stdio_guard() -> None:
    """Swallow BrokenPipeError on stdout/stderr writes.

    When the journal rotated or the terminal closed, the first print
    after the pipe died would otherwise end the process with a
    traceback. Writes simply stop succeeding instead.
    """

    class _Quiet:
        def __init__(self, stream: Any) -> None:
            self._stream = stream

        def write(self, data):  # noqa: ANN001 — duck-typed TextIO
            try:
                return self._stream.write(data)
            except (BrokenPipeError, OSError):
                return 0

        def flush(self):
            try:
                return self._stream.flush()
            except (BrokenPipeError, OSError):
                return None

        def __getattr__(self, name):  # delegate the rest (isatty, encoding…)
            return getattr(self._stream, name)

    sys.stdout = _Quiet(sys.stdout)
    sys.stderr = _Quiet(sys.stderr)


def harden() -> None:
    """The full launch hardening for the CLI entry point."""
    harden_path()
    install_stdio_guard()
