"""The `run_command` tool: shell in the working folder, always through the guard.

Off by default (`[tools] terminal = false` in config.toml) — the file and
web tools cover most work, and shell is the widest action surface there
is. When enabled, every single command still needs the owner's
confirmation in a dialog and is refused in unattended modes: the guard
decides, never the tool. The command is shown verbatim to the approver,
runs in the working folder, and its output is trimmed to a head/tail
window — the full stream tees to a spill file when truncation begins.

Session continuity (a bigger engine's shell snapshot): `cd` and `export`
persist across calls — the CWD rides a marker file, the environment
snapshot is re-sourced before every command, and secret-shaped names
never enter the on-disk snapshot (identity vars leak across sessions
through it).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.tools.registry import Tool, json_object_schema

DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 600
MAX_OUTPUT_CHARS = 4000
_SPILL_CHARS = 5_000_000
_SPILL_TTL_DAYS = 7
# Env names that never enter the on-disk snapshot (they leak across
# sessions via the shared file; values may also carry credentials).
_SECRET_NAME_RE = re.compile(r"(TOKEN|PASSWORD|SECRET|KEY|CREDENTIAL|PASSWD)", re.IGNORECASE)
_PWD_MARKER = "__REEVE_PWD"


def _snapshot_dir(workdir: Path) -> Path:
    return Path(workdir) / ".reeve-shell"


def _env_snapshot_path(workdir: Path) -> Path:
    return _snapshot_dir(workdir) / "env.sh"


def _cwd_path(workdir: Path) -> Path:
    return _snapshot_dir(workdir) / "cwd.txt"


def _update_env_snapshot(workdir: Path) -> None:
    """Capture `export -p` once per session, minus secret-shaped vars."""
    try:
        proc = subprocess.run(
            "export -p", shell=True, cwd=workdir, capture_output=True,
            text=True, timeout=10,
        )
        self_write_env_snapshot(proc.stdout or "", workdir)
    except (OSError, subprocess.TimeoutExpired):
        pass  # continuity is best-effort; the command still runs


def self_write_env_snapshot(raw_export_p: str, workdir: Path) -> None:
    """Filter a raw `export -p` dump into the on-disk snapshot.

    Secret-shaped names never land on disk (they leak across sessions
    through the shared snapshot file).
    """
    lines = [
        line for line in raw_export_p.splitlines()
        if line.strip() and not _SECRET_NAME_RE.search(line.split("=", 1)[0])
    ]
    path = _env_snapshot_path(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def _continuity_prefix(workdir: Path) -> str:
    """Re-source the snapshot + cd to the saved CWD before the command.

    The $(cat) sits in DOUBLE quotes — inside single quotes the command
    substitution never expands and the cd fails silently (caught live).
    """
    parts = []
    if _env_snapshot_path(workdir).exists():
        parts.append(f"source '{_env_snapshot_path(workdir)}' 2>/dev/null")
    if _cwd_path(workdir).exists():
        parts.append(f"cd \"$(cat '{_cwd_path(workdir)}')\" 2>/dev/null")
    return ("; ".join(parts) + "; ") if parts else ""


def _continuity_suffix(workdir: Path) -> str:
    """The command itself writes its final CWD and environment — a
    separate probe would see the workdir, not where the command ended."""
    raw_env = _snapshot_dir(workdir) / "env-raw.tmp"
    return (
        f"\nexport -p > '{raw_env}' 2>/dev/null"
        f"\nprintf '%s' \"$PWD\" > '{_cwd_path(workdir)}' 2>/dev/null"
    )


def _absorb_env_raw(workdir: Path) -> None:
    """Filter the command-written raw env dump into the snapshot."""
    raw = _snapshot_dir(workdir) / "env-raw.tmp"
    try:
        self_write_env_snapshot(raw.read_text(encoding="utf-8"), workdir)
        raw.unlink(missing_ok=True)
    except OSError:
        pass


def _spill_full_output(workdir: Path, output: str) -> Path | None:
    """Tee the full stream to a GC-bounded spill file when truncating."""
    spill_dir = Path(workdir) / ".reeve-shell" / "spill"
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        # GC: spill files older than the TTL are swept on the way in.
        import time as _time

        horizon = _time.time() - _SPILL_TTL_DAYS * 86400
        for old in spill_dir.glob("out-*.txt"):
            try:
                if old.stat().st_mtime < horizon:
                    old.unlink(missing_ok=True)
            except OSError:
                continue
        path = spill_dir / f"out-{int(_time.time())}.txt"
        path.write_text(output[:_SPILL_CHARS], encoding="utf-8")
        return path
    except OSError:
        return None


def _run_command_run(args: dict[str, Any], workdir: Path) -> str:
    command = str(args.get("command", "")).strip()
    if not command:
        return "Ошибка: пустая команда."
    raw_timeout = args.get("timeout_seconds")
    try:
        timeout = int(raw_timeout) if raw_timeout is not None else DEFAULT_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    timeout = max(1, min(timeout, MAX_TIMEOUT_SECONDS))
    first_call = not _env_snapshot_path(workdir).exists()
    if first_call:
        _update_env_snapshot(workdir)  # the baseline once per session
    full_command = (
        f"{_continuity_prefix(workdir)}{command}{_continuity_suffix(workdir)}"
    )
    try:
        proc = subprocess.run(
            full_command,
            shell=True,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"Ошибка: команда не уложилась в {timeout} с и была остановлена."
    except OSError as exc:
        return f"Ошибка: команду не удалось запустить ({exc.__class__.__name__})."
    _absorb_env_raw(workdir)  # new exports carry into the next call
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    trimmed_note = ""
    spill_path = None
    if len(output) > MAX_OUTPUT_CHARS:
        spill_path = _spill_full_output(workdir, output)
        head = int(MAX_OUTPUT_CHARS * 0.4)
        tail = MAX_OUTPUT_CHARS - head
        output = f"{output[:head]}\n…\n{output[-tail:]}"
        trimmed_note = (
            f"\n…(показаны начало и конец; полный вывод: {spill_path})"
            if spill_path
            else "\n…(вывод обрезан)"
        )
    status = "готово" if proc.returncode == 0 else f"код выхода {proc.returncode}"
    return f"[{status}]\n{output}{trimmed_note}" if output else f"[{status}] (вывода нет)"


def _run_command_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    del workdir  # the command itself is what the owner must see and judge
    command = str(args.get("command", "")).strip()
    return ApprovalNeed(
        title="команда shell",
        description=f"выполнить: {command[:500]}",
    )


run_command = Tool(
    name="run_command",
    description=(
        "Выполнить shell-команду в рабочей папке. Каждая команда — только "
        "с явного подтверждения владельца: в диалоге он увидит её текст и "
        "решит; в безлюдных режимах команды запрещены. Для содержимого "
        "файлов предпочтительны read_file/search_files — shell это крайняя "
        "мера (сборка, git, утилиты, которых нет среди инструментов)."
    ),
    parameters=json_object_schema(
        {
            "command": {"type": "string", "description": "Команда shell, выполняется в рабочей папке"},
            "timeout_seconds": {
                "type": "integer",
                "description": f"Таймаут в секундах (по умолчанию {DEFAULT_TIMEOUT_SECONDS}, максимум {MAX_TIMEOUT_SECONDS})",
            },
        },
        ["command"],
    ),
    approval=_run_command_approval,
    run=_run_command_run,
)
