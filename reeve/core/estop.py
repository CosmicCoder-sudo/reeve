"""ESTOP sentinel: a pause for NEW work that never kills what is running.

A sentinel file (`ESTOP` next to the SQLite database) makes the
scheduler skip its tick and new turns refuse to start, while in-flight
turns finish normally — the "finish what is running, take nothing new"
switch for suspending the laptop or stepping away. Two stat calls to
check; a corrupt or unreadable file still counts as engaged (fail
closed). Management: `reeve estop on|off|status`.
"""

from __future__ import annotations

from pathlib import Path

EXIT_ESTOP = "estop"


def estop_path(storage_dir: Path) -> Path:
    return Path(storage_dir) / "ESTOP"


def estop_engaged(storage_dir: Path) -> bool:
    """True while the sentinel exists — readable or not (fail closed)."""
    path = estop_path(storage_dir)
    try:
        return path.exists()
    except OSError:
        return True  # cannot even stat → assume the switch is on


def set_estop(storage_dir: Path, engaged: bool) -> bool:
    """Create or remove the sentinel; returns the resulting state."""
    path = estop_path(storage_dir)
    try:
        if engaged:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "Reeve ESTOP: новые ходы и задания не принимаются. "
                "Снимите: reeve estop off\n",
                encoding="utf-8",
            )
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass
    return estop_engaged(storage_dir)
