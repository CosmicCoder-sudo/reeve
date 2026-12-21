"""Background processes: long commands without blocking the turn.

Builds, dev servers, log watches — the terminal tool kills at its timeout,
so anything long-running needs a handle: `start_process` spawns detached
with output captured to a file next to the database, `poll_output` returns
the tail and the exit state, `kill_process` stops it. Same guard class as
the terminal: every start is confirmed by the owner, unattended modes
refuse. Handles live per loop and die with it.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.tools.registry import Tool, json_object_schema

MAX_LIVE_PROCESSES = 8
POLL_TAIL_CHARS = 4000


def build_process_tools(logs_dir: Path, box: dict[str, Any]) -> tuple[Tool, Tool, Tool]:
    """start/poll/kill bound to one loop (box holds the live registry)."""
    logs_dir = Path(logs_dir)
    procs: dict[str, dict[str, Any]] = box.setdefault("procs", {})

    def _live(handle: str) -> dict[str, Any] | None:
        entry = procs.get(handle)
        if entry is None:
            return None
        if entry["proc"].poll() is not None:
            return entry  # finished — still pollable until polled-dead cleanup
        return entry

    def start_run(args: dict[str, Any], workdir: Path) -> str:
        command = str(args.get("command", "")).strip()
        if not command:
            return "Ошибка: пустая команда."
        live = [h for h, e in procs.items() if e["proc"].poll() is None]
        if len(live) >= MAX_LIVE_PROCESSES:
            return (
                f"Ошибка: уже запущено {len(live)} фоновых процессов (лимит {MAX_LIVE_PROCESSES}). "
                "Завершите ненужные через kill_process."
            )
        handle = uuid.uuid4().hex[:8]
        log_path = logs_dir / f"{handle}.log"
        logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            with log_path.open("w", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=workdir,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except OSError as exc:
            return f"Ошибка: процесс не запущен ({exc.__class__.__name__})."
        procs[handle] = {"proc": proc, "log": log_path, "command": command, "started": handle}
        return (
            f"Процесс {handle} запущен (pid {proc.pid}): {command[:120]}. "
            "Вывод — poll_output(handle); остановить — kill_process(handle). "
            "Процесс продолжает работать после окончания хода."
        )

    def poll_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        entry = _live(str(args.get("handle", "")).strip())
        if entry is None:
            return f"Ошибка: процесс «{args.get('handle')}» не найден или уже вычищен."
        proc: subprocess.Popen = entry["proc"]
        try:
            tail = entry["log"].read_text(encoding="utf-8", errors="replace")[-POLL_TAIL_CHARS:]
        except OSError:
            tail = "(вывод недоступен)"
        running = proc.poll() is None
        status = "работает" if running else f"завершён, код выхода {proc.returncode}"
        head = f"[{entry['command'][:80]}] {status}"
        return f"{head}\n{tail or '(вывода пока нет)'}" + ("\n…(показан хвост)" if len(tail) >= POLL_TAIL_CHARS else "")

    def kill_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        handle = str(args.get("handle", "")).strip()
        entry = procs.get(handle)
        if entry is None:
            return f"Ошибка: процесс «{handle}» не найден."
        proc = entry["proc"]
        was_running = proc.poll() is None
        if was_running:
            try:
                import os
                import signal

                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return f"Процесс {handle} остановлен. Финальный вывод — poll_output."
        procs.pop(handle, None)
        return f"Процесс {handle} уже завершился (код {proc.returncode}) — запись вычищена."

    def approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
        command = str(args.get("command", ""))
        if command.strip():
            return ApprovalNeed(
                title="фоновый процесс",
                description=f"запустить без ожидания: {command[:300]}",
            )
        return None  # poll/kill of own handles are free

    start = Tool(
        name="start_process",
        description=(
            "Запустить долгую команду в фоне (сборка, dev-сервер, генерация) и не ждать: "
            "возвращает handle, вывод читается poll_output, остановка — kill_process. "
            "Каждый запуск — с подтверждения владельца. Вывод пишется в файл, команда "
            "работает и после окончания хода."
        ),
        parameters=json_object_schema(
            {"command": {"type": "string", "description": "Команда shell (выполняется в рабочей папке)"}},
            ["command"],
        ),
        approval=approval,
        run=start_run,
    )
    poll = Tool(
        name="poll_output",
        description="Вывод и статус фонового процесса по его handle (хвост до 4000 знаков, код выхода).",
        parameters=json_object_schema(
            {"handle": {"type": "string", "description": "id процесса из start_process"}},
            ["handle"],
        ),
        approval=lambda args, workdir: None,
        run=poll_run,
    )
    kill = Tool(
        name="kill_process",
        description="Остановить фоновый процесс по его handle и вычистить запись.",
        parameters=json_object_schema(
            {"handle": {"type": "string", "description": "id процесса из start_process"}},
            ["handle"],
        ),
        approval=lambda args, workdir: None,
        run=kill_run,
    )
    return start, poll, kill
