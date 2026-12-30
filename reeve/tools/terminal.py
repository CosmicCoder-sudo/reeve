"""The `run_command` tool: shell in the working folder, always through the guard.

Off by default (`[tools] terminal = false` in config.toml) — the file and
web tools cover most work, and shell is the widest action surface there
is. When enabled, every single command still needs the owner's
confirmation in a dialog and is refused in unattended modes: the guard
decides, never the tool. The command is shown verbatim to the approver,
runs in the working folder, and its output is cleaned of terminal codes
and trimmed to a head/tail window — the full stream tees to a spill file
when truncation begins.

Session continuity (a bigger engine's shell snapshot): `cd` and `export`
persist across calls — the CWD rides a marker file, the environment
snapshot is re-sourced before every command, and secret-shaped names
never enter the on-disk snapshot (identity vars leak across sessions
through it).
"""

from __future__ import annotations

import locale
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.core.output_hygiene import clean_output
from reeve.core.self_protection import command_refusal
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
# Sudo policy: the agent never handles passwords. "refuse" (default)
# turns every sudo command away; "cached" runs sudo only against the
# OWNER's own timestamp cache (`sudo -n` probe) — the password is typed
# by the owner in their terminal (`sudo -v`), the agent never sees it.
# A model piping passwords to `sudo -S` is a brute-force vector and is
# refused under every policy.
SUDO_REFUSE = "refuse"
SUDO_CACHED = "cached"
_SUDO_WORD_RE = re.compile(r"(?<![\w$-])sudo(?![-_\w])")
_SUDO_STDIN_RE = re.compile(r"\bsudo\b[^|;&\n]*?(--stdin|\s-\S*S\b)")


def sudo_policy_refusal(command: str, policy: str) -> str | None:
    """The honest refusal for a sudo command, or None when it may run."""
    if not _SUDO_WORD_RE.search(command):
        return None
    if _SUDO_STDIN_RE.search(command):
        return (
            "Ошибка: передавать пароль в 'sudo -S' из команды нельзя — это "
            "вектор перебора паролей. Владелец выполняет привилегированные "
            "команды сам или держит валидный кэш sudo."
        )
    if policy == SUDO_CACHED:
        return None  # runs, but only against the owner's sudo timestamp
    return (
        "Ошибка: команды с sudo отключены (по умолчанию). Владелец может "
        "разрешить их с опорой на свой кэш sudo: [tools] sudo = \"cached\" "
        "в config.toml — тогда перед командой нужно его 'sudo -v' в "
        "терминале; пароль агент не видит никогда."
    )


def sudo_cached_ok(workdir: Path) -> bool:
    """The owner's sudo timestamp is valid (`sudo -n true` succeeds)."""
    try:
        proc = subprocess.run(["sudo", "-n", "true"], cwd=workdir,
                              capture_output=True, text=True, timeout=10)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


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
        # POSIX `.`, не bash-овский `source`: /bin/sh на ubuntu — dash,
        # который `source` не знает и молча пропускает (ловилось на CI).
        parts.append(f". '{_env_snapshot_path(workdir)}' 2>/dev/null")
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


sudo_policy = [SUDO_REFUSE]  # per-tool-instance policy (the closure is it)


def _decode(raw: bytes | str | None) -> str:
    """Captured bytes as text in the locale's encoding (what text=True would
    have used); undecodable bytes are replaced, never fatal."""
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    return raw.decode(locale.getpreferredencoding(False), errors="replace")


def _run_command_run(args: dict[str, Any], workdir: Path) -> str:
    command = str(args.get("command", "")).strip()
    if not command:
        return "Ошибка: пустая команда."
    refusal = sudo_policy_refusal(command, sudo_policy[0])
    if refusal is not None:
        return refusal
    refusal = command_refusal(command, workdir)
    if refusal is not None:
        return refusal
    if _SUDO_WORD_RE.search(command) and not sudo_cached_ok(workdir):
        return (
            "Ошибка: кэш sudo владельца недействителен. Попросите владельца "
            "выполнить 'sudo -v' в терминале (пароль агент не видит) и "
            "повторите команду."
        )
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
        # Bytes, not text=True: universal newlines would turn every
        # carriage return into a line break before the cleaner sees it.
        proc = subprocess.run(
            full_command,
            shell=True,
            cwd=workdir,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"Ошибка: команда не уложилась в {timeout} с и была остановлена."
    except OSError as exc:
        return f"Ошибка: команду не удалось запустить ({exc.__class__.__name__})."
    _absorb_env_raw(workdir)  # new exports carry into the next call
    # The model reads text, not a terminal: colour and cursor codes go
    # before the window is cut, so no part of it is spent on them.
    output = (clean_output(_decode(proc.stdout)) + clean_output(_decode(proc.stderr))).strip()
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
    # The whole command, never a prefix: the owner approves exactly the
    # text that will run. A surface that cannot fit it must chunk the text
    # or refuse — never shorten it.
    return ApprovalNeed(
        title="команда shell",
        description=f"выполнить: {command}",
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
