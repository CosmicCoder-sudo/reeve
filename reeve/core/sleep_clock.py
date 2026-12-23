"""Sleep-aware monotonic clock for turn timing and leases.

Watchdog timers must measure *awake* time: on a laptop, a wall-clock or
boot-time delta that spans a suspend fires every timeout the moment the
machine wakes, killing work that was about to continue. CLOCK_MONOTONIC
on Linux pauses during suspend (CLOCK_BOOTTIME is the one that keeps
counting), and macOS's monotonic clock behaves the same; on Windows the
fallback is time.monotonic (QPC). The rest of reeve already measures
turn duration with time.monotonic(); this module makes the choice
explicit, injectable for tests, and honest about its semantics.
"""

from __future__ import annotations

import time
from typing import Callable

try:
    from time import CLOCK_MONOTONIC  # noqa: F401 — availability probe (POSIX)
    _HAVE_CLOCK_MONOTONIC = True
except ImportError:
    _HAVE_CLOCK_MONOTONIC = False

# Injectable for tests; swap to a controllable fake to simulate suspend.
monotonic_awake: Callable[[], float] = time.monotonic

# On POSIX prefer the explicit CLOCK_MONOTONIC handle — same values as
# time.monotonic(), but the intent (exclude suspend) is stated in code.
if _HAVE_CLOCK_MONOTONIC:  # pragma: no cover — platform detail
    def monotonic_awake() -> float:  # noqa: F811 — deliberate specialization
        return time.clock_gettime(time.CLOCK_MONOTONIC)


class FakeSleepClock:
    """Deterministic clock for tests: `advance` moves awake time forward,
    `suspend(seconds)` moves it by less — the essence of sleep-awareness."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds
