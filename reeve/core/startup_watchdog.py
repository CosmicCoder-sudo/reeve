"""Startup watchdog: respawn a serve that wedges before its loop runs.

Every other backstop assumes startup succeeded; none can fire if the
process deadlocks before it ever reaches the serving loop (the observed
class: every thread parked, zero logs, the service manager sees a live
PID). A daemon thread armed at the entry of `reeve serve` watches the
deadline; the startup path reports honest progress (config read, port
probed, server built) to move it, and the loop's start disarms the
watchdog entirely — the window guarded here is entry → serve_forever.

On fire: all-thread stacks go to stderr (faulthandler) and the process
exits with EX_SOFTWARE, which the systemd unit's Restart=on-failure
turns into a respawn. Slow-but-alive startups are not killed: only
explicit progress moves the deadline, and there are no silent extensions.

Env-only config, because reading config.toml is itself inside the
guarded window: `REEVE_STARTUP_WATCHDOG=0` disables,
`REEVE_STARTUP_WATCHDOG_TIMEOUT_S` overrides the budget (default 120).

IMPORT-LIGHTNESS is a correctness property: stdlib only, no reeve
imports — arming must precede the heavy imports a wedged startup
stalls in, and the fire path must not import anything itself.
"""

from __future__ import annotations

import faulthandler
import os
import threading
import time

EX_SOFTWARE = 70  # a service manager's Restart=on-failure respawns on this
DEFAULT_TIMEOUT_SECONDS = 120.0
# A startup that keeps reporting progress forever is its own wedge; the
# cap bounds it (an honest startup reports a handful of phases).
_MAX_EXTENSIONS = 120

_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()
_deadline = 0.0
_extensions = 0
_phase = ""
_on_fire = None  # injectable: tests record instead of exiting


def enabled() -> bool:
    return os.environ.get("REEVE_STARTUP_WATCHDOG", "") != "0"


def budget() -> float:
    raw = os.environ.get("REEVE_STARTUP_WATCHDOG_TIMEOUT_S", "")
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def arm(phase: str = "start", *, on_fire=None) -> None:
    """Arm the watchdog (idempotent: re-arming a live one just renames the phase)."""
    global _thread, _deadline, _extensions, _phase, _on_fire
    if not enabled():
        return
    with _lock:
        _on_fire = on_fire
        _phase = phase
        _extensions = 0
        _deadline = time.monotonic() + budget()
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_watch, name="reeve-startup-watchdog", daemon=True)
        _thread.start()


def progress(phase: str) -> None:
    """The startup path proves itself alive at a named step."""
    global _deadline, _extensions, _phase
    if not enabled():
        return
    with _lock:
        _phase = phase
        if _extensions >= _MAX_EXTENSIONS:
            return  # the deadline no longer moves: a forever-progressing start is a wedge
        _extensions += 1
        _deadline = time.monotonic() + budget()


def disarm() -> None:
    """The serving loop started — the guarded window is over."""
    _stop.set()


def _watch() -> None:
    while True:
        if _stop.wait(timeout=0.5):
            return
        with _lock:
            phase, left = _phase, _deadline - time.monotonic()
        if left > 0:
            continue
        # The startup is parked: say where, show every thread, exit for a respawn.
        import sys

        print(
            f"[reeve-startup-watchdog] запуск заклинил на фазе «{phase}»: за "
            f"{budget():.0f} с не дошли до цикла раздачи. Дамп стеков всех потоков, "
            f"выход {EX_SOFTWARE} — служба перезапустится.",
            file=sys.stderr,
        )
        faulthandler.dump_traceback()
        fire = _on_fire
        if fire is not None:
            fire(phase)
            return
        os._exit(EX_SOFTWARE)
