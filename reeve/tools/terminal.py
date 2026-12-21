"""The `run_command` tool: shell in the working folder, always through the guard.

Off by default (`[tools] terminal = false` in config.toml) — the file and
web tools cover most work, and shell is the widest action surface there
is. When enabled, every single command still needs the owner's
confirmation in a dialog and is refused in unattended modes: the guard
decides, never the tool. The command is shown verbatim to the approver,
runs in the working folder, and its output is trimmed to what fits in a
tool result.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.tools.registry import Tool, json_object_schema

DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 600
MAX_OUTPUT_CHARS = 4000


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
    try:
        proc = subprocess.run(
            command,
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
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    trimmed_note = ""
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS]
        trimmed_note = "\n…(вывод обрезан)"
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
