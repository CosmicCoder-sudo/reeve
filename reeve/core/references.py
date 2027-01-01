"""Context references: inline @-syntax attaches files, diffs and pages.

The owner already knows WHAT to attach — «@file:договор.pdf глянь пункт
5» — and typing the reference beats running tools for it. Expansion
happens at input time, one implementation behind both the CLI chat and
the desktop composer: the referenced content joins the message the way
pasted text would.

Kinds: @file:путь[:10-25] (business formats convert through the same
document extraction read_file uses), @folder:путь (a tree listing),
@diff / @staged (git diff of the working tree / the index), @git:N
(the last N commits with patches), @url:https://… (the same fetch +
text machinery as web_fetch).

Discipline: owner-initiated — no approval gate involved; every failure
becomes an honest named section, never a silent drop; caps keep a fat
reference from swallowing the context budget.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from reeve.tools import doc_extract
from reeve.tools.files import SKIP_DIRS
from reeve.tools.web import FetchError, format_fetch, perform_fetch

# @diff and @staged take no argument; the others require one.
REFERENCE = re.compile(r"@(?P<kind>file|folder|diff|staged|git|url)(?::(?P<arg>[^\s@]+))?")

ATTACH_HEADER = "--- Attached Context ---"
MAX_REF_CHARS = 20_000
MAX_TOTAL_CHARS = 60_000
MAX_FOLDER_ENTRIES = 200
MAX_FOLDER_DEPTH = 2
MAX_GIT_COMMITS = 10
_GIT_TIMEOUT = 15


def expand(text: str, workdir: Path) -> str:
    """Append an attached-context section for every @-reference found.

    Without references the text returns unchanged — expansion is a
    no-op for ordinary messages.
    """
    sections: list[str] = []
    for match in REFERENCE.finditer(text):
        kind, arg = match.group("kind"), match.group("arg")
        try:
            body = _render(kind, arg, workdir)
        except Exception as exc:  # noqa: BLE001 — a bad reference is data, not a crash
            body = f"ошибка: {type(exc).__name__}: {exc}"
        sections.append(f"[{match.group(0)}]\n{body}")
    if not sections:
        return text
    joined = "\n\n".join(sections)
    if len(joined) > MAX_TOTAL_CHARS:
        joined = joined[:MAX_TOTAL_CHARS] + "\n\n(приложенный контекст обрезан по лимиту 60 000 знаков)"
    return f"{text}\n\n{ATTACH_HEADER}\n\n{joined}"


def _render(kind: str, arg: str | None, workdir: Path) -> str:
    arg = arg or ""
    renderer = {
        "file": _render_file,
        "folder": _render_folder,
        "diff": lambda arg, workdir: _render_diff(workdir, staged=False),
        "staged": lambda arg, workdir: _render_diff(workdir, staged=True),
        "git": _render_git,
        "url": _render_url,
    }[kind]
    return renderer(arg, workdir)


# ---------------------------------------------------------------------- file

_RANGE = re.compile(r"^(?P<path>.*):(?P<start>\d+)-(?P<end>\d+)$")


_TRAILING = ".,;:!?)]»\"'…"


def _path_candidates(arg: str) -> list[str]:
    """The token as typed, then without sentence punctuation — the first
    existing one wins (so «a(1).txt» survives its closing paren)."""
    raw = arg.strip().strip('"')
    stripped = raw.rstrip(_TRAILING)
    if stripped and stripped != raw:
        return [stripped, raw]
    return [raw]


def _render_file(arg: str, workdir: Path) -> str:
    raw = arg.strip().strip('"')
    if not raw:
        return "укажите путь: @file:notes.py (или @file:notes.py:10-25)"
    match = _RANGE.match(raw)
    start = end = None
    if match:
        raw = match.group("path")
        start, end = int(match.group("start")), int(match.group("end"))
        candidates = [raw, raw.rstrip(_TRAILING)]
    else:
        candidates = _path_candidates(raw)
    path = None
    for candidate in candidates:
        resolved = Path(candidate).expanduser()
        resolved = resolved if resolved.is_absolute() else workdir / resolved
        if resolved.exists():
            path = resolved
            break
    if path is None:
        return f"файл не найден: {candidates[0]}"
    if path.is_dir():
        return f"это каталог — используйте @folder:{raw}"
    if doc_extract.known_document(path):
        text = doc_extract.extract(path)
    else:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, ValueError):
            return f"файл не читается как текст (UTF-8): {path}"
        except OSError as exc:
            return f"файл не читается: {exc}"
    if start is not None:
        lines = text.splitlines()
        text = "\n".join(lines[start - 1 : end])
    if len(text) > MAX_REF_CHARS:
        text = text[:MAX_REF_CHARS] + f"\n(обрезано до {MAX_REF_CHARS} знаков)"
    return text or "(файл пуст)"


# -------------------------------------------------------------------- folder

def _render_folder(arg: str, workdir: Path) -> str:
    raw = arg.strip().strip('"')
    if not raw:
        return "укажите каталог: @folder:src"
    base = None
    for candidate in _path_candidates(raw):
        resolved = Path(candidate).expanduser()
        resolved = resolved if resolved.is_absolute() else workdir / resolved
        if resolved.is_dir():
            base = resolved
            break
    if base is None:
        return f"каталог не найден: {_path_candidates(raw)[0]}"
    lines: list[str] = []

    def walk(folder: Path, depth: int) -> None:
        if len(lines) >= MAX_FOLDER_ENTRIES or depth > MAX_FOLDER_DEPTH:
            return
        try:
            entries = sorted(folder.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            return
        for entry in entries:
            if len(lines) >= MAX_FOLDER_ENTRIES:
                lines.append(f"(… и ещё больше — лимит {MAX_FOLDER_ENTRIES} записей)")
                return
            if entry.is_dir():
                if entry.name in SKIP_DIRS:
                    continue
                lines.append(f"{entry.name}/")
                walk(entry, depth + 1)
            else:
                lines.append(entry.name)

    walk(base, 1)
    return "\n".join(lines) or "(каталог пуст)"


# ----------------------------------------------------------------------- git

def _git(workdir: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 — fixed argv, owner-initiated
        ["git", "--no-pager", *args],
        cwd=workdir,
        capture_output=True,
        timeout=_GIT_TIMEOUT,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or f"git завершился с кодом {result.returncode}")
    return result.stdout.decode("utf-8", "replace")


def _render_diff(workdir: Path, staged: bool) -> str:
    args = ["diff", "--no-color"] + (["--cached"] if staged else [])
    try:
        diff = _git(workdir, *args)
    except FileNotFoundError:
        return "git не найден в системе"
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return f"git diff не удался: {exc}"
    diff = diff.strip()
    return diff or "(нет изменений)"


def _render_git(arg: str, workdir: Path) -> str:
    try:
        count = max(min(int(arg or "1"), MAX_GIT_COMMITS), 1)
    except ValueError:
        return f"@git ждёт число коммитов, получено «{arg}»"
    try:
        log = _git(workdir, "log", "--no-color", "-p", f"-{count}")
    except FileNotFoundError:
        return "git не найден в системе"
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return f"git log не удался: {exc}"
    return log.strip() or "(коммитов нет)"


# ----------------------------------------------------------------------- url

def _render_url(arg: str, workdir: Path) -> str:
    url = arg.strip().strip('"').rstrip(".,;:!?")
    if not url:
        return "укажите адрес: @url:https://example.com"
    try:
        outcome = perform_fetch(url, max_chars=MAX_REF_CHARS)
    except FetchError as exc:
        return f"страница не прочитана: {exc}"
    return format_fetch(outcome).strip()
