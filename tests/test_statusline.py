"""Tests for the animated work status line (frames and lifecycle)."""

from __future__ import annotations

import io

from rich.console import Console

from reeve.statusline import LOGO_FRAMES, FRAME_SECONDS, WorkStatus, _format_elapsed


def test_frames_uniform_and_filled():
    assert len(LOGO_FRAMES) >= 8  # enough steps for a smooth run
    heights = {len(frame) for frame in LOGO_FRAMES}
    widths = {len(line.plain) for frame in LOGO_FRAMES for line in frame}
    assert len(heights) == 1 and len(widths) == 1
    assert widths.pop() >= 15  # the ring is wide enough to read the R
    # Every frame carries the mark: the R is always visible inside.
    art = "\n".join(line.plain for line in LOGO_FRAMES[0])
    assert "██████╗" in art
    # The spark actually moves between frames.
    first = "\n".join(line.plain for line in LOGO_FRAMES[0])
    second = "\n".join(line.plain for line in LOGO_FRAMES[1])
    assert first != second


def test_format_elapsed():
    assert _format_elapsed(0.4) == "0 с"
    assert _format_elapsed(42) == "42 с"
    assert _format_elapsed(100) == "1 мин 40 с"


def test_status_noop_on_non_terminal():
    console = Console(file=io.StringIO(), force_terminal=False)
    status = WorkStatus(console)
    status.start()  # must not crash and must not create a live
    assert status._live is None
    status.set_note("⚙ read_file")
    status.stop()
    assert console.file.getvalue() == ""


def test_status_starts_and_stops_on_terminal():
    console = Console(file=io.StringIO(), force_terminal=True, width=80)
    status = WorkStatus(console)
    status.start()
    assert status._live is not None
    status.set_note("⚙ list_files")
    status.stop()
    assert status._live is None
    # Restarting after stop works (next turn of the dialog).
    status.start()
    assert status._live is not None
    status.stop()
