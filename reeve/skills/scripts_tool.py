"""The `run_skill_script` tool: audited skill scripts, run under the guard.

Skills ship scripts (the agentskills.io format has a scripts/ folder) —
many of the owner's packs are useless without running them. The runner
is narrow by construction: one Python file from an installed skill's
folder, no shell, provider secrets stripped from the environment, the
output cleaned and capped. Every run is re-audited on the spot (the
stored trust verdict judges the folder as instructions, not the code):
safe runs free, caution asks the owner through the guard, dangerous
refuses with the reasons — the guard itself is never bypassed.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.core.output_hygiene import clean_output
from reeve.core.skill_audit import CAUTION, DANGEROUS, SAFE, classify_script
from reeve.skills.loader import SkillsIndex
from reeve.tools.registry import Tool, json_object_schema
from reeve.tools.terminal import (
    MAX_OUTPUT_CHARS,
    MAX_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    _decode,
    _spill_full_output,
)

_SCRIPT_ENV_DROP = "REEVE_"  # provider keys and model settings are not the script's business


def script_env(env_path: Path | None, named: list[str]) -> dict[str, str]:
    """The script's environment: the host's, minus every REEVE_* secret,
    plus ONLY the variables the owner named in `[scripts] env` — their
    values come from the .env file, never from anywhere else. A REEVE_*
    name in the list is refused even if present."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(_SCRIPT_ENV_DROP)}
    wanted = [name for name in named if name and not name.startswith(_SCRIPT_ENV_DROP)]
    if wanted and env_path is not None:
        from reeve.config import parse_env_file

        try:
            values = parse_env_file(env_path.read_text(encoding="utf-8"))
        except OSError:
            values = {}
        for name in wanted:
            if values.get(name):
                env[name] = values[name]
    return env


def _resolve_script(index: SkillsIndex, args: dict[str, Any]) -> tuple[str, Path | None]:
    """(error, path) for the requested skill script; path=None on any error."""
    name = str(args.get("skill", "")).strip()
    skill = index.get(name)
    if skill is None:
        known = ", ".join(index.names()) or "нет"
        return (f"Ошибка: навык «{name}» не найден. Доступны: {known}.", None)
    raw = str(args.get("script", "")).strip()
    if not raw:
        return ("Ошибка: не указан script — относительный путь внутри папки навыка.", None)
    target = (skill.dir / raw).resolve(strict=False)
    try:
        target.relative_to(skill.dir.resolve())
    except ValueError:
        return (f"Ошибка: путь {raw} выходит за папку навыка — так нельзя.", None)
    if not target.is_file():
        return (f"Ошибка: файла нет в навыке «{skill.name}»: {raw}.", None)
    if target.suffix != ".py":
        return (
            f"Ошибка: {raw} — не Python. Аудитор читает только .py; такой файл "
            "запускается владельцем вручную или через run_command (с подтверждением).",
            None,
        )
    return ("", target)


def build_run_script_tool(
    index: SkillsIndex,
    *,
    env_path: Path | None = None,
    env_names: list[str] | None = None,
) -> Tool:
    """A tool bound to a loaded skills index; `env_names` are the
    `[scripts] env` allowlist the owner named for connector secrets."""

    def run(args: dict[str, Any], workdir: Path) -> str:
        from reeve.skills.curator import stamp_usage

        error, script = _resolve_script(index, args)
        if error or script is None:
            return error
        skill = index.get(str(args.get("skill", "")).strip())
        if skill is not None:
            stamp_usage(skill.dir, used=True)
        verdict = classify_script(script)
        if verdict.verdict == DANGEROUS:
            return (
                f"Ошибка: скрипт {args.get('script')} не прошёл аудит и не будет запущен. "
                "Причины: " + "; ".join(verdict.reasons) + ". "
                "Обходить нельзя — сообщите владельцу, что скрипт требует ручной проверки."
            )
        raw_timeout = args.get("timeout_seconds")
        try:
            timeout = int(raw_timeout) if raw_timeout is not None else DEFAULT_TIMEOUT_SECONDS
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT_SECONDS
        timeout = max(1, min(timeout, MAX_TIMEOUT_SECONDS))
        argv = [str(item) for item in args.get("args", []) if str(item).strip()]
        try:
            proc = subprocess.run(
                [sys.executable, str(script), *argv],
                cwd=workdir,
                capture_output=True,
                timeout=timeout,
                env=script_env(env_path, env_names or []),
            )
        except subprocess.TimeoutExpired:
            return f"Ошибка: скрипт не уложился в {timeout} с и был остановлен."
        except OSError as exc:
            return f"Ошибка: скрипт не удалось запустить ({exc.__class__.__name__})."
        output = (clean_output(_decode(proc.stdout)) + clean_output(_decode(proc.stderr))).strip()
        trimmed_note = ""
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
        audit_note = "" if verdict.verdict == SAFE else f" (аудит: {'; '.join(verdict.reasons)})"
        return f"[{status}]{audit_note}\n{output}{trimmed_note}" if output else f"[{status}]{audit_note} (вывода нет)"

    def approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
        error, script = _resolve_script(index, args)
        if error or script is None:
            return None  # run() reports the error honestly
        verdict = classify_script(script)
        if verdict.verdict in (CAUTION,):
            return ApprovalNeed(
                title="скрипт навыка",
                description=f"{args.get('skill')}/{args.get('script')}: " + "; ".join(verdict.reasons),
            )
        return None  # safe runs free; dangerous never reaches the gate — run() refuses

    return Tool(
        name="run_skill_script",
        description=(
            "Запустить скрипт из установленного навыка (только .py, только из папки "
            "навыка). Скрипт проходит статический аудит при каждом запуске: чистые "
            "утилиты выполняются свободно, сетевые и пишущие — с подтверждением "
            "владельца, опасные (динамический код, shell) отклоняются с причинами. "
            "Аргументы скрипта — список строк args."
        ),
        parameters=json_object_schema(
            {
                "skill": {"type": "string", "description": "Имя навыка из индекса"},
                "script": {
                    "type": "string",
                    "description": "Путь скрипта внутри папки навыка, например scripts/fetch.py",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Аргументы командной строки скрипта (строки)",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": f"Таймаут в секундах (по умолчанию {DEFAULT_TIMEOUT_SECONDS}, максимум {MAX_TIMEOUT_SECONDS})",
                },
            },
            ["skill", "script"],
        ),
        approval=approval,
        run=run,
    )
