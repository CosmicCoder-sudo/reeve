"""The running Reeve runtime is not agent-deletable.

Deleting the interpreter this process boots from — or the venv it lives
in — bricks the install: the agent cannot repair it, because the agent
no longer starts. The same applies to the secrets file and the live
storage. The protection is a floor UNDER the guard: no flag switches it
off, a confirmation does not lift it, and the refusal is returned to the
model as an explanation — the same way guard refusals travel.

Protected: this process's interpreter and venv, the base interpreter the
venv was built on (from pyvenv.cfg), and whatever the runtime registers
at startup (the `.env` the secrets live in, the storage database and its
side files). Deliberately NOT protected: any other venv, interpreter or
project on the machine — the agent may freely manage other environments.

The file-tool check is exact (a resolved path either is protected or
is not). The shell check is a conservative net over the command text —
destructive verbs near a protected spelling are refused; a net can
over-refuse an innocent line, never let a destructive one through.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from pathlib import Path

_extra_lock = threading.Lock()
_extra: set[str] = set()

# Destructive shapes the shell net looks for, per command segment.
_DELETE_VERB_RE = re.compile(r"(?<![\w/.-])(rm|unlink|shred|mv|truncate|find|dd)(?![\w-])")
_DD_OF_RE = re.compile(r"\bof=\s*(\S+)")
_FIND_DELETE_RE = re.compile(r"-delete\b")
_REDIRECT_RE = re.compile(r"(>{1,2})\s*(\S+)")


def register_protected(path: str | Path) -> None:
    """Add a runtime-owned path (the secrets file, the storage database)."""
    with _extra_lock:
        _extra.add(str(Path(path).expanduser().resolve()))


def _protected() -> list[Path]:
    """The protected set: the running interpreter, its venv, the venv's base, plus registrations."""
    paths: list[Path] = []
    try:
        paths.append(Path(sys.executable).resolve())       # the running interpreter
        paths.append(Path(sys.prefix).resolve())           # the venv root: everything inside
        base = getattr(sys, "_base_executable", None) or ""
        if base:
            paths.append(Path(base).resolve())
        home_line = ""
        try:
            for line in (Path(sys.prefix) / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
                if line.lower().startswith("home"):
                    home_line = line.split("=", 1)[1].strip()
                    break
        except OSError:
            pass
        if home_line:
            paths.append(Path(os.path.expanduser(home_line)).resolve())  # the base interpreter's home
    except (OSError, ValueError):  # noqa: BLE001 — a broken runtime description must not crash the tools
        pass
    with _extra_lock:
        paths.extend(Path(item) for item in _extra)
    return paths


def is_protected(path: str | Path) -> bool:
    """True when the path is a protected file or lives inside a protected directory."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, ValueError):
        return False
    for protected in _protected():
        if resolved == protected or protected in resolved.parents:
            return True
    return False


def write_refusal(path: str | Path) -> str | None:
    """The file-tool refusal: writing into the runtime's own environment."""
    if not is_protected(path):
        return None
    return (
        f"Ошибка: путь «{path}» — часть исполняющей среды самого агента "
        "(интерпретатор, venv, ключи или хранилище). Запись и правка запрещены "
        "безусловно: снесённая среда не чинится агентом — он перестанет запускаться. "
        "Другие проекты и окружения не ограничены."
    )


def command_refusal(command: str, workdir: str | Path) -> str | None:
    """The shell refusal: a destructive shape near a protected spelling.

    The command is split into segments (`;`, `&&`, `|`, newlines) so an
    innocent reference to the venv in one segment does not condemn an
    unrelated removal in another. Over-refusal is possible and accepted:
    the owner can always run the rare blocked line by hand.
    """
    workdir = Path(workdir)
    spellings: list[str] = []
    for protected in _protected():
        spellings.append(str(protected))
        try:
            relative = os.path.relpath(protected, workdir)
            if not relative.startswith(".."):
                spellings.append(relative)
        except ValueError:
            pass
    if not spellings:
        return None
    for segment in re.split(r"[;|&]|\n", command):
        is_destructive = bool(_DELETE_VERB_RE.search(segment))
        redirect_targets = [m.group(2) for m in _REDIRECT_RE.finditer(segment)]
        dd_targets = [m.group(1) for m in _DD_OF_RE.finditer(segment)]
        is_destructive = is_destructive or bool(_FIND_DELETE_RE.search(segment))
        for spelling in spellings:
            hits_mention = _mentions(segment, spelling)
            if not hits_mention:
                continue
            if is_destructive:
                return _shell_refusal_text(spelling)
            for target in redirect_targets + dd_targets:
                if _mentions(target, spelling) or _same_path(target, spelling, workdir):
                    return _shell_refusal_text(spelling)
    return None


def _mentions(text: str, spelling: str) -> bool:
    """Does the text carry this path spelling as a whole token?"""
    escaped = re.escape(spelling)
    return bool(re.search(escaped + r"(?=$|[/\\<>'\"`\s;|&),])", text))


def _same_path(target: str, spelling: str, workdir: Path) -> bool:
    """A redirect target that resolves to the protected path itself."""
    candidate = target.strip("'\"")
    if not candidate:
        return False
    try:
        resolved = Path(candidate).expanduser()
        if not resolved.is_absolute():
            resolved = workdir / resolved
        return resolved.resolve() == Path(spelling).resolve()
    except (OSError, ValueError):
        return False


def _shell_refusal_text(spelling: str) -> str:
    return (
        f"Ошибка: команда удаляет или перезаписывает часть исполняющей среды агента "
        f"(«{spelling}»). Это запрещено безусловно — и подтверждение владельца здесь не "
        "помогает: снесённая среда не чинится агентом, он перестанет запускаться. "
        "Если цель действительно в этом, выполните команду вручную в своём терминале."
    )
