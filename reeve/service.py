"""The systemd user service for `reeve serve`.

Autostart at login/boot (linger), restart on failure, and logs in the
journal — replaces the manual serve lifecycle. The unit is generated
per machine: the interpreter is the one running this command, the
working directory is the current one, so the default config/state
locations resolve identically.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

UNIT_NAME = "reeve-serve.service"


def unit_text(python_exe: str, workdir: Path) -> str:
    """The systemd user unit for the serve entry point."""
    return f"""\

[Unit]
Description=Reeve personal agent (serve)
After=network-online.target

[Service]
Type=simple
ExecStart={python_exe} -m reeve.cli serve
WorkingDirectory={workdir}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""


def _systemctl(*args: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def install(python_exe: str | None = None, workdir: Path | None = None) -> str:
    """Write the unit, daemon-reload, enable and start. Returns a status
    line for the CLI."""
    exe = python_exe or sys.executable
    wd = Path(workdir) if workdir else Path.cwd()
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / UNIT_NAME
    unit_path.write_text(unit_text(exe, str(wd)), encoding="utf-8")
    _systemctl("daemon-reload")
    code, out = _systemctl("enable", "--now", UNIT_NAME)
    if code != 0:
        return f"Юнит записан ({unit_path}), но systemctl не смог включить службу: {out}"
    return f"Служба установлена и запущена: systemctl --user status {UNIT_NAME}"


def uninstall() -> str:
    """Stop, disable and remove the unit."""
    _systemctl("disable", "--now", UNIT_NAME)
    unit_path = Path.home() / ".config" / "systemd" / "user" / UNIT_NAME
    try:
        unit_path.unlink()
    except FileNotFoundError:
        return "Служба не установлена."
    _systemctl("daemon-reload")
    return f"Служба остановлена и удалена ({unit_path} больше нет)."


def status() -> str:
    code, out = _systemctl("status", UNIT_NAME)
    return out or f"Служба {UNIT_NAME} не найдена."
