"""Background processes: long commands without blocking the turn.

Builds, dev servers, log watches — the terminal tool kills at its timeout,
so anything long-running needs a handle: `start_process` spawns detached
with output captured to a file next to the database, `poll_output` returns
the tail and the exit state, `kill_process` stops it. Same guard class as
the terminal: every start is confirmed by the owner, unattended modes
refuse. Handles live per loop and die with it.

Completion notices (a bigger engine's wait policy): a process started
with `notify_on_complete` needs no polling — its exit (or a
`watch_patterns` regex hit in the fresh output) lands as a notice in the
registry, the loop injects it into the transcript at the next iteration
boundary, and entry points with a live channel run a follow-up turn so
the owner hears about the finished build without asking. The poll
breaker teaches the same lesson at the tool level: after two unchanged
polls of a notifying process the result says to stop polling.
"""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.core.cgroup_scope import scoped_command
from reeve.core.output_hygiene import clean_output
from reeve.core.process_id import identity, is_alive, pid_is_ours
from reeve.core.supervisor import ChildSupervisor
from reeve.tools.registry import Tool, json_object_schema

MAX_LIVE_PROCESSES = 8
POLL_TAIL_CHARS = 4000
# Two consecutive unchanged polls are enough to know polling is pointless.
_POLL_BREAKER_AFTER = 2
_PATTERN_TAIL_CHARS = 600
# Compiled patterns per entry are stored pre-compiled; invalid regex in
# the arguments is reported by the start call, not raised.
_MAX_PATTERNS = 5

# The synthetic notice text rides as a user turn for follow-ups and as a
# transcript system message mid-turn — one marker for both paths.
NOTICE_MARKER = "[Фоновый процесс]"


def _read_log(path: Path) -> str:
    """The log as written, line endings untranslated.

    A text-mode read would turn every carriage return into a line break
    before the cleaner sees it: a progress bar would become a line per
    tick instead of the one line it overwrites.
    """
    return path.read_bytes().decode("utf-8", errors="replace")


def build_process_tools(logs_dir: Path, box: dict[str, Any]) -> tuple[Tool, Tool, Tool]:
    """start/poll/kill bound to one loop (box holds the live registry)."""
    logs_dir = Path(logs_dir)
    procs: dict[str, dict[str, Any]] = box.setdefault("procs", {})
    _adopt_checkpoint(logs_dir, procs)

    def _live(handle: str) -> dict[str, Any] | None:
        entry = procs.get(handle)
        if entry is None:
            return None
        return entry  # finished entries stay pollable until the cleanup

    def start_run(args: dict[str, Any], workdir: Path) -> str:
        command = str(args.get("command", "")).strip()
        if not command:
            return "Ошибка: пустая команда."
        patterns_raw = args.get("watch_patterns") or []
        if not isinstance(patterns_raw, list):
            return "Ошибка: watch_patterns должен быть списком строк-регэкспов."
        patterns_raw = [str(p) for p in patterns_raw[:_MAX_PATTERNS]]
        try:
            patterns = [re.compile(p) for p in patterns_raw]
        except re.error as exc:
            return f"Ошибка: некорректный регэксп в watch_patterns ({exc})."
        notify = bool(args.get("notify_on_complete", False))
        live = [h for h, e in procs.items() if e["proc"].poll() is None]
        if len(live) >= MAX_LIVE_PROCESSES:
            return (
                f"Ошибка: уже запущено {len(live)} фоновых процессов (лимит {MAX_LIVE_PROCESSES}). "
                "Завершите ненужные через kill_process."
            )
        handle = uuid.uuid4().hex[:8]
        log_path = logs_dir / f"{handle}.log"
        logs_dir.mkdir(parents=True, exist_ok=True)
        supervisor = ChildSupervisor()  # reaps the child if the agent dies
        try:
            with log_path.open("w", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    scoped_command(command),
                    shell=True,
                    cwd=workdir,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except OSError as exc:
            supervisor.dispose()
            return f"Ошибка: процесс не запущен ({exc.__class__.__name__})."
        # PID-reuse safety: the recorded (pid, start-time) pair is what
        # kill later re-validates; the supervisor owns the process group
        # in case this agent process dies first.
        ident = identity(proc.pid)
        supervisor.register(proc.pid)  # the child leads its own group
        procs[handle] = {
            "proc": proc,
            "log": log_path,
            "command": command,
            "started": handle,
            "notify": notify,
            "patterns": patterns,
            "matched": set(),
            "scan_offset": 0,
            "unchanged": 0,
            "notices": [],
            "identity": ident,
            "supervisor": supervisor,
        }
        write_checkpoint(logs_dir, procs)  # crash-safe: adopted on the next boot
        hint = (
            " Завершение придёт отдельным уведомлением — опрос не нужен."
            if notify
            else " Вывод — poll_output(handle); остановить — kill_process(handle)."
        )
        return (
            f"Процесс {handle} запущен (pid {proc.pid}): {command[:120]}.{hint} "
            "Процесс продолжает работать после окончания хода."
        )

    def _scan_patterns(entry: dict[str, Any]) -> None:
        """Check fresh output for watch-pattern hits; queue one notice per pattern."""
        if not entry["patterns"]:
            return
        try:
            text = _read_log(entry["log"])
        except OSError:
            return
        # Offsets live in the cleaned text: a colour code must not split
        # the very word the owner asked to watch for.
        text = clean_output(text)
        fresh = text[entry["scan_offset"]:]
        entry["scan_offset"] = len(text)
        if not fresh:
            return
        for index, pattern in enumerate(entry["patterns"]):
            if index in entry["matched"]:
                continue
            hit = pattern.search(fresh)
            if hit:
                entry["matched"].add(index)
                excerpt_start = max(hit.start() - 100, 0)
                excerpt = fresh[excerpt_start : hit.start() + _PATTERN_TAIL_CHARS]
                entry["notices"].append(
                    {"handle": entry["started"], "kind": "pattern",
                     "pattern": pattern.pattern, "excerpt": excerpt.strip()[:_PATTERN_TAIL_CHARS]}
                )

    def poll_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        entry = _live(str(args.get("handle", "")).strip())
        if entry is None:
            return f"Ошибка: процесс «{args.get('handle')}» не найден или уже вычищен."
        proc: subprocess.Popen = entry["proc"]
        _scan_patterns(entry)
        try:
            text = _read_log(entry["log"])
        except OSError:
            text = ""
        # The window is cut over the cleaned tail; the poll breaker below
        # compares the raw log, so a growing colour code still counts as change.
        tail = clean_output(text)[-POLL_TAIL_CHARS:]
        running = proc.poll() is None
        status = "работает" if running else f"завершён, код выхода {proc.returncode}"
        head = f"[{entry['command'][:80]}] {status}"
        result = f"{head}\n{tail or '(вывода пока нет)'}" + ("\n…(показан хвост)" if len(tail) >= POLL_TAIL_CHARS else "")
        if running and entry["notify"]:
            # Poll breaker: nothing new twice in a row → say so and stop.
            if text == entry.get("_last_text"):
                entry["unchanged"] = int(entry.get("unchanged", 0)) + 1
            else:
                entry["unchanged"] = 0
            entry["_last_text"] = text
            if entry["unchanged"] >= _POLL_BREAKER_AFTER:
                result += (
                    f"\n\nВывод не меняется уже {_POLL_BREAKER_AFTER} опроса подряд. "
                    "Хватите опрашивать: процесс завершится сам и пришлёт уведомление. "
                    "Займитесь другим делом или завершите ход."
                )
        return result

    def kill_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        handle = str(args.get("handle", "")).strip()
        entry = procs.get(handle)
        if entry is None:
            return f"Ошибка: процесс «{handle}» не найден."
        proc = entry["proc"]
        # PID-reuse guard: signal only the process we spawned — a recycled
        # pid reports a different kernel start time and is refused.
        ident = entry.get("identity")
        same_process = bool(
            proc.poll() is None
            and ident is not None
            and pid_is_ours(proc.pid, ident.start_time)
        )
        if same_process:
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
            entry.get("supervisor").dispose()
            return f"Процесс {handle} остановлен. Финальный вывод — poll_output."
        if proc.poll() is not None:
            procs.pop(handle, None)
            if entry.get("supervisor") is not None:
                entry["supervisor"].dispose()
            return f"Процесс {handle} уже завершился (код {proc.returncode}) — запись вычищена."
        # Still "running" by Popen, but the identity check failed: the pid
        # was recycled — do NOT signal an unrelated process.
        procs.pop(handle, None)
        if entry.get("supervisor") is not None:
            entry["supervisor"].dispose()
        return (
            f"Ошибка: pid процесса {handle} переиспользован другой программой — "
            "сигнал не отправлен, запись вычищена."
        )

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
            "возвращает handle, остановка — kill_process. Каждый запуск — с подтверждения "
            "владельца. С notify_on_complete=true завершение (или срабатывание "
            "watch_patterns в свежем выводе) придёт отдельным уведомлением — опрашивать "
            "не нужно. Вывод пишется в файл, команда работает и после окончания хода."
        ),
        parameters=json_object_schema(
            {
                "command": {"type": "string", "description": "Команда shell (выполняется в рабочей папке)"},
                "notify_on_complete": {"type": "boolean", "description": "Пришлать уведомление о завершении вместо опроса"},
                "watch_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Регэкспы: уведомление при первом совпадении в свежем выводе",
                },
            },
            ["command"],
        ),
        approval=approval,
        run=start_run,
    )
    poll = Tool(
        name="poll_output",
        description="Вывод и статус фонового процесса по его handle (хвост до 4000 знаков, код выхода). Для процессов с notify_on_complete опрос почти не нужен — уведомление приходит само.",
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


# ------------------------------------------------------------- notices API


def _checkpoint_path(logs_dir: Path) -> Path:
    return Path(logs_dir) / "checkpoint.json"


def write_checkpoint(logs_dir: Path, procs: dict[str, dict[str, Any]]) -> None:
    """A crash checkpoint of running background processes (atomic)."""
    rows = []
    for handle, entry in procs.items():
        ident = entry.get("identity")
        if ident is None or entry["proc"].poll() is not None:
            continue
        rows.append({"handle": handle, "pid": ident.pid,
                     "start_time": ident.start_time, "command": entry["command"]})
    path = _checkpoint_path(Path(logs_dir))
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"procs": rows}, ensure_ascii=False), encoding="utf-8")
        import os as _os

        _os.replace(tmp, path)
    except OSError:
        pass


class _ExternalProc:
    """A live foreign process adopted from a checkpoint: liveness by
    /proc + identity (poll() cannot work — it is not our child)."""

    def __init__(self, pid: int, start_time: str) -> None:
        self.pid = pid
        self._start_time = start_time

    def poll(self) -> int | None:
        return None if pid_is_ours(self.pid, self._start_time) else 1


def _adopt_checkpoint(logs_dir: Path, procs: dict[str, dict[str, Any]]) -> None:
    """Boot: «что стало с моими фоновыми заданиями, пока агента не было».

    Still-alive pids are adopted (poll works through the identity probe);
    dead ones leave a one-line receipt in the log file's tail — read by
    the next poll_output, never replayed as notifications.
    """
    path = _checkpoint_path(Path(logs_dir))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    adopted = 0
    for row in data.get("procs", []):
        handle = str(row.get("handle", ""))[:16] or uuid.uuid4().hex[:8]
        pid = int(row.get("pid", 0))
        start_time = str(row.get("start_time", ""))
        command = str(row.get("command", ""))
        if pid_is_ours(pid, start_time):
            procs.setdefault(handle, {
                "proc": _ExternalProc(pid, start_time),
                "log": Path(logs_dir) / f"{handle}.log",
                "command": command,
                "started": handle,
                "notify": False,  # receipts only — never replayed as notices
                "patterns": [],
                "matched": set(),
                "scan_offset": 0,
                "unchanged": 0,
                "notices": [],
                "identity": identity(pid),
                "supervisor": None,
            })
            adopted += 1
        else:
            log_path = Path(logs_dir) / f"{handle}.log"
            try:
                tail = clean_output(_read_log(log_path))[-2000:]
            except OSError:
                tail = "(лог недоступен)"
            try:
                log_path.with_suffix(".receipt.txt").write_text(
                    f"Процесс завершился, пока агент был неактивен.\nКоманда: {command}\n\n{tail}",
                    encoding="utf-8",
                )
            except OSError:
                pass
    if adopted:
        path.unlink(missing_ok=True)  # consumed
    else:
        path.unlink(missing_ok=True)


def collect_notices(box: dict[str, Any]) -> list[dict[str, Any]]:
    """Drain queued notices; exit-notice entries are cleaned up after.

    Each notice: {handle, command, kind: exit|pattern, code?, excerpt?}.
    The caller (loop / entry-point worker) turns them into transcript
    messages or a follow-up turn. Called between iterations mid-turn and
    after a turn by the channel workers.
    """
    procs: dict[str, dict[str, Any]] = box.setdefault("procs", {})
    notices: list[dict[str, Any]] = []
    for handle, entry in list(procs.items()):
        notices.extend(entry.get("notices", []))
        entry["notices"] = []
        if entry.get("notify") and entry["proc"].poll() is not None:
            notices.append(
                {"handle": handle, "command": entry["command"],
                 "kind": "exit", "code": entry["proc"].returncode}
            )
            procs.pop(handle, None)  # exit notice delivered — no zombie record
            supervisor = entry.get("supervisor")
            if supervisor is not None:
                supervisor.dispose()  # the child finished normally
    return notices


def format_notices(notices: list[dict[str, Any]]) -> str:
    """Notices as one synthetic turn text (user message for follow-ups)."""
    lines = [NOTICE_MARKER]
    for notice in notices:
        if notice["kind"] == "exit":
            verdict = "успешно" if notice.get("code") == 0 else f"код выхода {notice.get('code')}"
            lines.append(f"Процесс {notice['handle']} завершился ({verdict}): {notice['command'][:120]}.")
            lines.append("Финальный вывод читается через poll_output по handle, если он ещё нужен.")
        else:
            lines.append(
                f"В выводе процесса {notice['handle']} сработал паттерн «{notice.get('pattern', '')}»:"
            )
            excerpt = str(notice.get("excerpt", ""))[:400]
            if excerpt:
                lines.append(excerpt)
    return "\n".join(lines)
