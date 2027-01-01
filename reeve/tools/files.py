"""M1 file tools: read, list, search, write, edit, undo.

The working folder is the base for all paths. Paths outside it are only
possible with the guard's confirmation (in a dialog); in unattended modes
the guard refuses them — the tools do not decide policy, the guard does.

Every write/edit that changes an existing file journals the previous
content first (archive + journal next to the database), so `undo_edit`
can restore it — the trust feature for «агент испортил файл». The undo
machinery activates only when `configure_undo` was called (the runtime
wires it to the state directory); without it the tools behave as before.
"""

from __future__ import annotations

import ast
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.core.self_protection import write_refusal
from reeve.tools import doc_extract
from reeve.tools.registry import Tool, json_object_schema

# Directories that are never interesting to the agent and only bloat the answer.
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache"}

# Read limits — so the model does not swallow the whole context.
MAX_FILE_BYTES = 1_000_000
DEFAULT_MAX_LINES = 400
MAX_LIST_ENTRIES = 500
MAX_SEARCH_RESULTS = 50
MAX_LINE_CHARS = 300


def _resolve(workdir: Path, raw_path: str | Path) -> Path:
    """Absolute path from a relative one (base — the working folder); .. is honored."""
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = workdir / candidate
    return candidate.resolve(strict=False)


def _is_inside(workdir: Path, path: Path) -> bool:
    try:
        path.relative_to(workdir)
    except ValueError:
        return False
    return True


def _outside_need(workdir: Path, path: Path, title: str, action: str) -> ApprovalNeed | None:
    if _is_inside(workdir, path):
        return None
    return ApprovalNeed(title=title, description=f"{action} {path}")


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


def _display(workdir: Path, path: Path) -> str:
    try:
        return path.relative_to(workdir).as_posix()
    except ValueError:
        return str(path)


def is_probably_binary(chunk: bytes) -> bool:
    return b"\0" in chunk


# --------------------------------------------------------------- undo journal
# Configured by the runtime (assemble_tools): previous versions of changed
# files are archived and journaled so undo_edit can restore them. None =
# feature off (plain M1 behaviour, e.g. in tests that do not wire it).
_undo_archive_dir: Path | None = None
_undo_journal: Path | None = None


def configure_undo(archive_dir: Path, journal_path: Path) -> None:
    """Activate the undo journal for write/edit (runtime wiring)."""
    global _undo_archive_dir, _undo_journal
    _undo_archive_dir = Path(archive_dir)
    _undo_journal = Path(journal_path)


def _journal_previous_version(path: Path, tool: str) -> None:
    """Archive the file's current content and journal it (crash-safe order:
    the archive lands on disk before any write happens). Never raises."""
    if _undo_archive_dir is None or _undo_journal is None or not path.is_file():
        return
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return  # restorable versions only for text files we can hold
        with path.open("rb") as handle:
            if is_probably_binary(handle.read(8192)):
                return
        previous = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return  # binary or unreadable — nothing restorable to journal
    try:
        _undo_archive_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(previous.encode("utf-8")).hexdigest()[:16]
        archive = _undo_archive_dir / f"{digest}.txt"
        if not archive.exists():
            archive.write_text(previous, encoding="utf-8")
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "path": str(path),
            "archive": archive.name,
            "tool": tool,
        }
        with _undo_journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        return  # journaling failed — better no undo than a broken write


# ---------------------------------------------------------------- read_file

def _read_file_run(args: dict[str, Any], workdir: Path) -> str:
    path = _resolve(workdir, args["path"])
    if not path.is_file():
        return f"Ошибка: файл не найден: {_display(workdir, path)}."
    if doc_extract.known_document(path):
        return _read_document(path, args, workdir)
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        return (
            f"Ошибка: файл слишком большой ({_human_size(size)}): {_display(workdir, path)}. "
            "Возьмите search_files по содержимому или скопируйте нужный фрагмент в новый файл."
        )
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, ValueError):
        return f"Ошибка: файл не является текстовым (UTF-8): {_display(workdir, path)}."
    return _paginate(text, args)


def _read_document(path: Path, args: dict[str, Any], workdir: Path) -> str:
    """Business formats convert to text first, then paginate as usual."""
    size = path.stat().st_size
    if size > doc_extract.MAX_DOC_FILE_BYTES:
        return f"Ошибка: документ слишком большой ({_human_size(size)}): {_display(workdir, path)}."
    text = doc_extract.extract(path)
    return _paginate(text, args)


def _paginate(text: str, args: dict[str, Any]) -> str:
    lines = text.splitlines()
    total = len(lines)
    start_line = max(int(args.get("start_line", 1)), 1)
    max_lines = max(int(args.get("max_lines", DEFAULT_MAX_LINES)), 1)
    selected = lines[start_line - 1 : start_line - 1 + max_lines]
    if not selected and start_line > total:
        return f"Ошибка: строка {start_line} за пределами файла (всего строк: {total})."
    result = "\n".join(selected)
    shown_to = start_line - 1 + len(selected)
    note = ""
    if total > shown_to:
        note = f"\n\n(показаны строки {start_line}–{shown_to} из {total}; продолжение: start_line={shown_to + 1})"
    return f"{result}{note}"


def _read_file_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    return _outside_need(workdir, _resolve(workdir, args.get("path", "")), "чтение вне рабочей папки", "прочитать файл")


read_file = Tool(
    name="read_file",
    description=(
        "Прочитать файл из рабочей папки. Большие файлы читаются "
        "по частям: start_line (с какой строки) и max_lines (сколько строк, "
        "по умолчанию 400); в конце ответа подсказка, как продолжить. "
        "Бизнес-документы автоматически преобразуются в текст: .docx, .xlsx, "
        ".pdf, .ipynb, базы SQLite (.db/.sqlite); устаревшие .doc/.xls/.ppt "
        "нужно пересохранить."
    ),
    parameters=json_object_schema(
        {
            "path": {"type": "string", "description": "Путь файла относительно рабочей папки (или абсолютный)"},
            "start_line": {"type": "integer", "description": "Номер первой строки, по умолчанию 1"},
            "max_lines": {"type": "integer", "description": "Сколько строк показать, по умолчанию 400"},
        },
        ["path"],
    ),
    approval=_read_file_approval,
    run=_read_file_run,
)


# ---------------------------------------------------------------- list_files

def _walk_entries(root: Path, workdir: Path) -> list[str]:
    entries: list[str] = []
    dirs: list[Path] = []
    files: list[Path] = []
    for item in sorted(root.iterdir()):
        if item.is_dir():
            if item.name in SKIP_DIRS or item.name.startswith("."):
                continue
            dirs.append(item)
        else:
            files.append(item)
    for directory in dirs:
        entries.append(_display(workdir, directory) + "/")
    for file in files:
        try:
            size = file.stat().st_size
        except OSError:
            size = 0
        entries.append(f"{_display(workdir, file)} ({_human_size(size)})")
    # Recurse into subfolders.
    for directory in dirs:
        if len(entries) >= MAX_LIST_ENTRIES:
            entries.append("…(показ не полон — лимит записей)")
            break
        entries.append("")
        entries.append(f"{_display(workdir, directory)}/")
        entries.extend(_walk_entries(directory, workdir))
    return entries


def _list_files_run(args: dict[str, Any], workdir: Path) -> str:
    root = _resolve(workdir, args.get("path", "."))
    if not root.is_dir():
        return f"Ошибка: каталог не найден: {_display(workdir, root)}."
    entries = _walk_entries(root, workdir)
    if not entries:
        return f"Каталог пуст: {_display(workdir, root)}."
    trimmed = entries[:MAX_LIST_ENTRIES]
    note = ""
    if len(entries) > MAX_LIST_ENTRIES:
        note = f"\n…и ещё {len(entries) - MAX_LIST_ENTRIES} записей (лимит {MAX_LIST_ENTRIES})"
    return "\n".join(trimmed) + note


def _list_files_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    return _outside_need(workdir, _resolve(workdir, args.get("path", ".")), "чтение вне рабочей папки", "просмотреть каталог")


list_files = Tool(
    name="list_files",
    description="Показать файлы и подпапки рабочей папки (рекурсивно, размеры файлов). Папки кончаются «/».",
    parameters=json_object_schema(
        {"path": {"type": "string", "description": "Подкаталог, по умолчанию корень рабочей папки"}},
        [],
    ),
    approval=_list_files_approval,
    run=_list_files_run,
)


# ------------------------------------------------------------- search_files

def _search_in_file(path: Path, query: str, workdir: Path, limit: int, found: list[str]) -> bool:
    """Search a substring (case-insensitive) in one file. False — the file was skipped."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return False
        with path.open("rb") as handle:
            if is_probably_binary(handle.read(8192)):
                return False
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    needle = query.lower()
    for lineno, line in enumerate(text.splitlines(), start=1):
        if needle in line.lower():
            trimmed = line.strip()
            if len(trimmed) > MAX_LINE_CHARS:
                trimmed = trimmed[:MAX_LINE_CHARS] + "…"
            found.append(f"{_display(workdir, path)}:{lineno}: {trimmed}")
            if len(found) >= limit:
                return True
    return True


def _search_files_run(args: dict[str, Any], workdir: Path) -> str:
    query = str(args["query"])
    limit = max(int(args.get("max_results", MAX_SEARCH_RESULTS)), 1)
    root = _resolve(workdir, args.get("path", "."))
    found: list[str] = []
    files: list[Path] = [root] if root.is_file() else sorted(root.rglob("*")) if root.is_dir() else []
    if root.is_dir():
        files = [p for p in files if p.is_file() and not any(part in SKIP_DIRS or part.startswith(".") for part in p.parts)]
    for path in files:
        _search_in_file(path, query, workdir, limit, found)
        if len(found) >= limit:
            break
    if not found:
        return f"Совпадений не найдено: «{query}»."
    note = f"\n(показаны первые {limit} совпадений)" if len(found) >= limit else ""
    return "\n".join(found) + note


def _search_files_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    return _outside_need(workdir, _resolve(workdir, args.get("path", ".")), "чтение вне рабочей папки", "искать в каталоге")


search_files = Tool(
    name="search_files",
    description=(
        "Найти подстроку в текстовых файлах рабочей папки (без учёта регистра). "
        "Возвращает совпадения вида «путь:строка: текст»."
    ),
    parameters=json_object_schema(
        {
            "query": {"type": "string", "description": "Что искать"},
            "path": {"type": "string", "description": "Подкаталог или файл, по умолчанию вся рабочая папка"},
            "max_results": {"type": "integer", "description": "Максимум совпадений, по умолчанию 50"},
        },
        ["query"],
    ),
    approval=_search_files_approval,
    run=_search_files_run,
)


# ---------------------------------------------------------------- write_file

def _verify_written(path: Path, expected: bytes) -> str | None:
    """Re-read what actually landed on the disk; None — it is exactly what we wrote.

    The write returning is not the write landing: a full disk, a concurrent
    rewrite, a flaky mount all surface as a mismatch here, and the model
    finds out now — not when it builds its next three steps on the file.
    """
    try:
        landed = path.read_bytes()
    except OSError as exc:
        return f"перечитать файл не удалось ({exc.__class__.__name__})"
    if landed != expected:
        return f"на диске {len(landed)} байт вместо записанных {len(expected)}"
    return None


def _syntax_note(path: Path, content: str) -> str:
    """A warning when a written artifact does not parse (Python, JSON).

    The write landed — re-reading confirmed it — but a file the model will
    run or load must not sit broken: the note names the place now, so the
    fix happens this turn, not after the first crash. A warning, not an
    error: the write itself succeeded, and a deliberately broken file is
    the owner's business.
    """
    suffix = path.suffix.lower()
    try:
        if suffix in {".py", ".pyw"}:
            ast.parse(content)
        elif suffix == ".json":
            json.loads(content)
        else:
            return ""
    except (SyntaxError, ValueError) as exc:
        line = getattr(exc, "lineno", None)
        column = getattr(exc, "offset", None) or getattr(exc, "colno", None)
        where = f"строка {line}" if line else "место не указано"
        if column:
            where += f", столбец {column}"
        return (
            f"\n⚠ Файл записан, но синтаксис {suffix} не собирается ({where}: {str(exc)[:140]}). "
            "Исправьте до запуска или загрузки; если сломанный файл и был целью — игнорируйте."
        )
    return ""


def _write_file_run(args: dict[str, Any], workdir: Path) -> str:
    path = _resolve(workdir, args["path"])
    refusal = write_refusal(path)
    if refusal is not None:
        return refusal
    content = str(args.get("content", ""))
    if path.exists() and path.read_text(encoding="utf-8", errors="replace") != content:
        _journal_previous_version(path, "write_file")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    path.write_bytes(data)
    problem = _verify_written(path, data)
    if problem is not None:
        return (
            f"Ошибка: запись в {_display(workdir, path)} не подтвердилась при перечитывании "
            f"({problem}). Не полагайтесь на содержимое: перечитайте файл (read_file) и "
            "повторите запись при необходимости."
        )
    return f"Записано {_human_size(len(data))} (проверено перечитыванием): {_display(workdir, path)}." + _syntax_note(
        path, content
    )


def _write_file_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    raw = str(args.get("path", ""))
    size = len(str(args.get("content", "")).encode("utf-8"))
    return _outside_need(
        workdir,
        _resolve(workdir, raw),
        "запись вне рабочей папки",
        f"создать/перезаписать файл {raw} ({_human_size(size)})",
    )


write_file = Tool(
    name="write_file",
    description=(
        "Создать или перезаписать текстовый файл в рабочей папке (UTF-8, "
        "недостающие папки создаются). ВНИМАНИЕ: содержимое пишется целиком, "
        "старое — безвозвратно; чтобы дополнить файл, сначала прочитайте его."
    ),
    parameters=json_object_schema(
        {
            "path": {"type": "string", "description": "Путь файла относительно рабочей папки (или абсолютный)"},
            "content": {"type": "string", "description": "Полное содержимое файла"},
        },
        ["path", "content"],
    ),
    approval=_write_file_approval,
    run=_write_file_run,
)


# ---------------------------------------------------------------- edit_file

def _edit_file_run(args: dict[str, Any], workdir: Path) -> str:
    path = _resolve(workdir, args["path"])
    refusal = write_refusal(path)
    if refusal is not None:
        return refusal
    if not path.is_file():
        return f"Ошибка: файл не найден: {_display(workdir, path)}."
    if path.stat().st_size > MAX_FILE_BYTES:
        return (
            f"Ошибка: файл слишком большой для правки ({_human_size(path.stat().st_size)}): "
            f"{_display(workdir, path)}."
        )
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, ValueError):
        return f"Ошибка: файл не является текстовым (UTF-8): {_display(workdir, path)}."
    old = str(args.get("old_string", ""))
    new = str(args.get("new_string", ""))
    if not old:
        return "Ошибка: old_string пуст — укажите точный фрагмент, который нужно заменить."
    replace_all = bool(args.get("replace_all", False))
    count = text.count(old)
    if count == 0:
        return (
            f"Ошибка: фрагмент не найден в {_display(workdir, path)}. Перечитайте файл "
            "(read_file) и скопируйте фрагмент точно, включая пробелы и переводы строк."
        )
    if count > 1 and not replace_all:
        return (
            f"Ошибка: фрагмент встречается {count} раз в {_display(workdir, path)}. "
            "Сделайте old_string уникальным (добавьте соседние строки) или передайте "
            "replace_all=true, чтобы заменить все вхождения."
        )
    replacements = count if replace_all else 1
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    if updated != text:
        _journal_previous_version(path, "edit_file")
    data = updated.encode("utf-8")
    path.write_bytes(data)
    problem = _verify_written(path, data)
    if problem is not None:
        return (
            f"Ошибка: правка {_display(workdir, path)} не подтвердилась при перечитывании "
            f"({problem}). Перечитайте файл (read_file), прежде чем продолжать."
        )
    return (
        f"Готово: заменено {replacements} вхожд. в {_display(workdir, path)} "
        f"(новый размер {_human_size(len(data))}, проверено перечитыванием)."
    ) + _syntax_note(path, updated)


def _edit_file_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    raw = str(args.get("path", ""))
    return _outside_need(workdir, _resolve(workdir, raw), "правка вне рабочей папки", f"отредактировать файл {raw}")


edit_file = Tool(
    name="edit_file",
    description=(
        "Точечная правка существующего файла: заменить точный фрагмент "
        "(old_string) на новый (new_string). Фрагмент должен совпадать "
        "посимвольно — сначала прочитайте файл (read_file) и возьмите "
        "фрагмент оттуда, включая пробелы и переводы строк. Если фрагмент "
        "встречается несколько раз, сделайте его уникальным или передайте "
        "replace_all=true. Для новых файлов используйте write_file."
    ),
    parameters=json_object_schema(
        {
            "path": {"type": "string", "description": "Путь файла относительно рабочей папки (или абсолютный)"},
            "old_string": {"type": "string", "description": "Точный фрагмент, который заменить"},
            "new_string": {"type": "string", "description": "Чем заменить (пустая строка = удалить фрагмент)"},
            "replace_all": {"type": "boolean", "description": "Заменить все вхождения (по умолчанию false)"},
        },
        ["path", "old_string", "new_string"],
    ),
    approval=_edit_file_approval,
    run=_edit_file_run,
)


# ---------------------------------------------------------------- undo_edit

def _read_journal() -> list[dict[str, Any]]:
    if _undo_journal is None or not _undo_journal.is_file():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for line in _undo_journal.read_text(encoding="utf-8").splitlines():
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("path") and data.get("archive"):
                entries.append(data)
    except OSError:
        return []
    return entries


def _write_journal(entries: list[dict[str, Any]]) -> None:
    assert _undo_journal is not None
    tmp = _undo_journal.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    tmp.replace(_undo_journal)


def _undo_edit_run(args: dict[str, Any], workdir: Path) -> str:
    entries = _read_journal()
    if not entries:
        return "Журнал пуст: нечего откатывать (правки ещё не делались или уже отменены)."
    wanted = str(args.get("path", "")).strip()
    if wanted:
        resolved = str(_resolve(workdir, wanted))
        candidates = [e for e in entries if e["path"] == resolved]
        if not candidates:
            return f"Ошибка: в журнале нет правок файла {wanted}."
        entry = candidates[-1]
    else:
        entry = entries[-1]
    archive = (_undo_archive_dir / str(entry["archive"])) if _undo_archive_dir else None
    if archive is None or not archive.is_file():
        return "Ошибка: архивная версия не найдена — откат невозможен."
    target = Path(entry["path"])
    refusal = write_refusal(target)
    if refusal is not None:
        return refusal
    restored = archive.read_text(encoding="utf-8")
    # The undo itself is a write — journal the CURRENT content first, so the
    # chain stays walkable in both directions.
    _journal_previous_version(target, "undo_edit")
    target.parent.mkdir(parents=True, exist_ok=True)
    data = restored.encode("utf-8")
    target.write_bytes(data)
    problem = _verify_written(target, data)
    if problem is not None:
        return (
            f"Ошибка: откат {target} не подтвердился при перечитывании ({problem}). "
            "Проверьте файл вручную перед дальнейшей работой."
        )
    remaining = [e for e in entries if e is not entry]
    _write_journal(remaining)
    return (
        f"Восстановлена версия {target} от {entry['ts']} (правка через {entry['tool']}). "
        "Повторный undo_edit откатит к ещё более ранней версии, если она есть в журнале."
    )


def _undo_edit_approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
    entries = _read_journal()
    wanted = str(args.get("path", "")).strip()
    if wanted:
        return _outside_need(workdir, _resolve(workdir, wanted), "откат вне рабочей папки", f"восстановить файл {wanted}")
    if entries:
        last = Path(entries[-1]["path"])
        return _outside_need(workdir, last, "откат вне рабочей папки", f"восстановить файл {last.name}")
    return None


undo_edit = Tool(
    name="undo_edit",
    description=(
        "Откатить последнюю правку файла агентом (write_file/edit_file): вернётся "
        "содержимое ДО правки. path — какой файл (пусто — последний изменённый). "
        "Каждый вызов откатывает на одну правку назад по журналу. Чтение через "
        "read_file после отката не требуется — файл уже восстановлен."
    ),
    parameters=json_object_schema(
        {"path": {"type": "string", "description": "Какой файл откатить (пусто — последний изменённый)"}},
        [],
    ),
    approval=_undo_edit_approval,
    run=_undo_edit_run,
)
