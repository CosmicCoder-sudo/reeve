"""Tests for the built-in M1 tools (file tools + the web_search stub)."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.tools import build_registry
from reeve.tools.files import MAX_LIST_ENTRIES, MAX_SEARCH_RESULTS


def run_tool(name: str, args: dict, workdir: Path) -> str:
    registry = build_registry()
    return registry.execute(name, args, workdir)


# ---------------------------------------------------------------- read_file

def test_read_file_returns_content(tmp_path):
    (tmp_path / "notes.txt").write_text("первая\nвторая\n", encoding="utf-8")
    assert run_tool("read_file", {"path": "notes.txt"}, tmp_path) == "первая\nвторая\n".rstrip()


def test_read_file_missing_file_is_error_text(tmp_path):
    result = run_tool("read_file", {"path": "нет-такого.txt"}, tmp_path)
    assert result.startswith("Ошибка") and "нет-такого.txt" in result


def test_read_file_partial_by_lines(tmp_path):
    (tmp_path / "big.txt").write_text("\n".join(f"строка {i}" for i in range(1, 31)), encoding="utf-8")
    result = run_tool("read_file", {"path": "big.txt", "start_line": 25, "max_lines": 10}, tmp_path)
    assert "строка 25" in result
    assert "строка 30" in result


def test_read_file_long_file_suggests_continuation(tmp_path):
    (tmp_path / "long.txt").write_text("\n".join(f"L{i}" for i in range(1, 1001)), encoding="utf-8")
    result = run_tool("read_file", {"path": "long.txt"}, tmp_path)
    assert "start_line=401" in result


def test_read_file_non_utf8_is_error(tmp_path):
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00binary")
    result = run_tool("read_file", {"path": "bin.dat"}, tmp_path)
    assert "не является текстовым" in result


def test_read_file_outside_workdir_needs_approval(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    from reeve.tools.files import read_file

    need = read_file.approval({"path": str(outside)}, tmp_path)
    assert need is not None and "вне рабочей папки" in need.title


# --------------------------------------------------------------- list_files

def test_list_files_recursive_with_sizes(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "plan.md").write_text("план", encoding="utf-8")
    (tmp_path / "report.txt").write_text("x" * 2048, encoding="utf-8")
    result = run_tool("list_files", {}, tmp_path)
    assert "docs/" in result
    assert "docs/plan.md" in result
    assert "report.txt (2.0 КБ)" in result


def test_list_files_skips_technical_dirs(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x", encoding="utf-8")
    result = run_tool("list_files", {}, tmp_path)
    assert ".git" not in result
    assert "__pycache__" not in result
    assert "src/app.py" in result


def test_list_files_cap(tmp_path):
    for i in range(MAX_LIST_ENTRIES + 50):
        (tmp_path / f"f{i:04}.txt").write_text("x", encoding="utf-8")
    result = run_tool("list_files", {}, tmp_path)
    assert "лимит" in result


def test_list_files_empty_and_missing(tmp_path):
    empty = tmp_path / "пусто"
    empty.mkdir()
    assert "пуст" in run_tool("list_files", {"path": "пусто"}, tmp_path)
    assert "Ошибка" in run_tool("list_files", {"path": "нет"}, tmp_path)


# ------------------------------------------------------------- search_files

def test_search_files_finds_with_line_numbers(tmp_path):
    (tmp_path / "a.txt").write_text("кот\nсобака\nКотенок\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("кот в доме\n", encoding="utf-8")
    result = run_tool("search_files", {"query": "кот"}, tmp_path)
    assert "a.txt:1: кот" in result
    assert "a.txt:3: Котенок" in result  # без учёта регистра
    assert "b.txt:1: кот в доме" in result


def test_search_files_no_match(tmp_path):
    (tmp_path / "a.txt").write_text("текст\n", encoding="utf-8")
    result = run_tool("search_files", {"query": "носорог"}, tmp_path)
    assert "Совпадений не найдено" in result


def test_search_files_respects_max_results(tmp_path):
    (tmp_path / "a.txt").write_text("\n".join(["игла"] * 200), encoding="utf-8")
    result = run_tool("search_files", {"query": "игла", "max_results": 5}, tmp_path)
    assert result.count("игла") == 5


def test_search_files_skips_binary(tmp_path):
    (tmp_path / "blob.bin").write_bytes("игла\x00игла".encode("utf-8"))
    result = run_tool("search_files", {"query": "игла"}, tmp_path)
    assert "Совпадений не найдено" in result


# --------------------------------------------------------------- write_file

def test_write_file_creates_parents_and_reports_size(tmp_path):
    result = run_tool("write_file", {"path": "проект/заметки/plan.md", "content": "план дня"}, tmp_path)
    target = tmp_path / "проект" / "заметки" / "plan.md"
    assert target.read_text(encoding="utf-8") == "план дня"
    assert "Записано" in result and "15 Б" in result


def test_write_file_overwrites(tmp_path):
    (tmp_path / "f.txt").write_text("старое", encoding="utf-8")
    run_tool("write_file", {"path": "f.txt", "content": "новое"}, tmp_path)
    assert (tmp_path / "f.txt").read_text(encoding="utf-8") == "новое"


def test_write_file_outside_workdir_needs_approval(tmp_path):
    from reeve.tools.files import write_file

    need = write_file.approval({"path": "/etc/hosts", "content": "x"}, tmp_path)
    assert need is not None
    assert "запись вне рабочей папки" in need.title
    assert "/etc/hosts" in need.description


def test_write_inside_workdir_is_free(tmp_path):
    from reeve.tools.files import write_file

    assert write_file.approval({"path": "новый.txt", "content": "x"}, tmp_path) is None


def test_relative_escape_is_outside(tmp_path):
    """A "../x" path escapes the working folder — the guard must see that."""
    from reeve.tools.files import write_file

    need = write_file.approval({"path": "../утечка.txt", "content": "x"}, tmp_path)
    assert need is not None


# ------------------------------------------------------------------ misc

def test_web_search_stub_is_honest(tmp_path):
    result = run_tool("web_search", {"query": "погода"}, tmp_path)
    assert "не реализован" in result


def test_registry_unknown_tool_and_missing_args(tmp_path):
    registry = build_registry()
    assert "неизвестный инструмент" in registry.execute("абракадабра", {}, tmp_path)
    assert "обязательные аргументы" in registry.execute("write_file", {"path": "x.txt"}, tmp_path)


def test_registry_schemas_respect_enabled_filter():
    registry = build_registry()
    schemas = registry.wire_schemas(["read_file"])
    assert len(schemas) == 1
    assert schemas[0]["function"]["name"] == "read_file"
    assert schemas[0]["type"] == "function"


def test_registry_duplicate_register_raises():
    registry = build_registry()
    with pytest.raises(ValueError, match="уже зарегистрирован"):
        registry.register(registry.get("read_file"))


def test_registry_rejects_non_dict_arguments(tmp_path):
    registry = build_registry()
    result = registry.execute("read_file", ["не", "словарь"], tmp_path)
    assert "должны быть объектом" in result


def test_web_search_stub_quotes_query(tmp_path):
    result = run_tool("web_search", {"query": "погода в Казани"}, tmp_path)
    assert "погода в Казани" in result
