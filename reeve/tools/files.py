"""M1 file tools: read, list, search, write, edit.

The working folder is the base for all paths. Paths outside it are only
possible with the guard's confirmation (in a dialog); in unattended modes
the guard refuses them — the tools do not decide policy, the guard does.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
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


# ---------------------------------------------------------------- read_file

def _read_file_run(args: dict[str, Any], workdir: Path) -> str:
    path = _resolve(workdir, args["path"])
    if not path.is_file():
        return f"Ошибка: файл не найден: {_display(workdir, path)}."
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
        "Прочитать текстовый файл из рабочей папки. Большие файлы читаются "
        "по частям: start_line (с какой строки) и max_lines (сколько строк, "
        "по умолчанию 400); в конце ответа подсказка, как продолжить."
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

def _write_file_run(args: dict[str, Any], workdir: Path) -> str:
    path = _resolve(workdir, args["path"])
    content = str(args.get("content", ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    path.write_bytes(data)
    return f"Записано {_human_size(len(data))}: {_display(workdir, path)}."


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
    path.write_text(updated, encoding="utf-8")
    return (
        f"Готово: заменено {replacements} вхожд. в {_display(workdir, path)} "
        f"(новый размер {_human_size(len(updated.encode('utf-8')))})."
    )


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
