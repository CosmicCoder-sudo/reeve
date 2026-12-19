"""Animated status line for `reeve chat`: the brand mark lives in the terminal.

While the model works, the CLI shows the circuit-R mark as ASCII art with
a spark running around the ring (the same motif as the animated brand
video), next to a live «Работаю… 1 мин 40 с» counter. Built on rich.Live;
on a non-terminal output it is a no-op, so pipes and CI stay clean.
"""

from __future__ import annotations

import time
from typing import TextIO

from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

GOLD = "gold3"
GOLD_DIM = "dark_yellow"
SPARK = "bright_cyan"

# The letter R in ANSI-shadow style, the static heart of the mark.
_R_ART = [
    "██████╗ ",
    "██╔══██╗",
    "██████╔╝",
    "██╔══██╗",
    "██║  ██║",
    "╚═╝  ╚═╝",
]

_RING_W = 18  # inner width of the ring (between the side walls)
_RING_H = 10  # total height including top and bottom walls


def _build_frames() -> list[list[Text]]:
    """Precompute the ring frames: a bright segment runs clockwise."""
    width = _RING_W + 2
    height = _RING_H
    # Perimeter coordinates, clockwise from the top-left corner.
    perimeter: list[tuple[int, int]] = []
    for x in range(1, width - 1):
        perimeter.append((0, x))
    for y in range(1, height - 1):
        perimeter.append((y, width - 1))
    for x in range(width - 2, 0, -1):
        perimeter.append((height - 1, x))
    for y in range(height - 2, 0, -1):
        perimeter.append((y, 0))

    # Static cyan node on the left wall — the logo's signature dot.
    node_y = height // 2

    # The R art centered inside the ring.
    art_x = (width - len(_R_ART[0])) // 2
    art_y = (height - len(_R_ART)) // 2

    frames: list[list[Text]] = []
    steps = len(perimeter)
    for start in range(0, steps, 2):
        grid = [[" "] * width for _ in range(height)]
        for x in range(1, width - 1):
            grid[0][x] = "─"
            grid[height - 1][x] = "─"
        for y in range(1, height - 1):
            grid[y][0] = "│"
            grid[y][width - 1] = "│"
        grid[0][0], grid[0][width - 1] = "╭", "╮"
        grid[height - 1][0], grid[height - 1][width - 1] = "╰", "╯"
        for dy, row in enumerate(_R_ART):
            for dx, char in enumerate(row):
                grid[art_y + dy][art_x + dx] = char
        # The running spark: a bright head with a short fading tail.
        positions = [perimeter[(start - k) % steps] for k in range(4)]
        for index, (y, x) in enumerate(positions):
            grid[y][x] = "●" if index == 0 else "∙"
        frame: list[Text] = []
        for y, row in enumerate(grid):
            line = Text()
            for x, char in enumerate(row):
                if (y, x) == (node_y, 0):
                    line.append("●", style=f"bold {SPARK}")
                elif char == "●":
                    line.append(char, style=f"bold {SPARK}")
                elif char == "∙":
                    line.append(char, style=GOLD_DIM)
                elif char in "█╔╚═╝║":
                    line.append(char, style=f"bold {GOLD}")
                else:
                    line.append(char, style=GOLD_DIM)
            frame.append(line)
        frames.append(frame)
    return frames


LOGO_FRAMES = _build_frames()
FRAME_SECONDS = 0.12


def _format_elapsed(seconds: float) -> str:
    """«42 с» / «1 мин 40 с» — the way the owner reads elapsed time."""
    total = int(seconds)
    if total < 60:
        return f"{total} с"
    return f"{total // 60} мин {total % 60} с"


class WorkStatus:
    """The animated mark + elapsed counter shown while a turn runs.

    `start()` begins the animation; `stop()` removes it (transient — the
    streaming answer takes the line after that). On a non-terminal console
    everything is a no-op.
    """

    def __init__(self, console: Console, label: str = "Работаю") -> None:
        self._console = console
        self._label = label
        self._live: Live | None = None
        self._started_at: float = 0.0
        self._extra: str = ""

    def start(self) -> None:
        if self._live is not None or not self._console.is_terminal:
            return
        self._started_at = time.monotonic()
        self._live = Live(
            self._render(),
            console=self._console,
            transient=True,
            refresh_per_second=8,
            vertical_overflow="visible",
        )
        self._live.start()

    def set_note(self, text: str) -> None:
        """A short extra line under the counter (e.g. the current tool)."""
        self._extra = text
        if self._live is not None:
            self._live.update(self._render())

    def stop(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    def _render(self) -> Group:
        frame = LOGO_FRAMES[int(time.monotonic() / FRAME_SECONDS) % len(LOGO_FRAMES)]
        counter = Text(
            f"{self._label}… {_format_elapsed(time.monotonic() - self._started_at)}",
            style=f"bold {GOLD}",
        )
        parts: list[object] = [*frame, counter]
        if self._extra:
            parts.append(Text(self._extra, style=GOLD_DIM))
        return Group(*parts)


def is_interactive(stream: TextIO | None = None) -> bool:
    """Can this session show the live animation at all?"""
    return Console(file=stream).is_terminal if stream is not None else True
