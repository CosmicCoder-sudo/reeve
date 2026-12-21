"""Undo journal: previous versions archived, restore works, chain walks."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from reeve.tools import build_registry  # noqa: E402
from reeve.tools import files as files_mod  # noqa: E402
from reeve.tools.files import configure_undo, undo_edit  # noqa: E402


@pytest.fixture(autouse=True)
def reset_undo_globals(monkeypatch):
    """configure_undo mutates module state — every test starts clean."""
    monkeypatch.setattr(files_mod, "_undo_archive_dir", None)
    monkeypatch.setattr(files_mod, "_undo_journal", None)


@pytest.fixture()
def undo_env(tmp_path):
    configure_undo(tmp_path / "undo", tmp_path / "undo.jsonl")
    registry = build_registry()
    return registry, tmp_path


def run_tool(registry, name, args, workdir):
    return registry.execute(name, args, workdir)


def test_write_and_edit_journal_versions(undo_env):
    registry, tmp_path = undo_env
    (tmp_path / "doc.txt").write_text("версия 1", encoding="utf-8")
    run_tool(registry, "write_file", {"path": "doc.txt", "content": "версия 2"}, tmp_path)
    run_tool(registry, "edit_file", {"path": "doc.txt", "old_string": "версия 2", "new_string": "версия 3"}, tmp_path)
    result = run_tool(registry, "undo_edit", {}, tmp_path)
    assert "Восстановлена" in result
    assert (tmp_path / "doc.txt").read_text(encoding="utf-8") == "версия 2"
    result = run_tool(registry, "undo_edit", {"path": "doc.txt"}, tmp_path)
    assert (tmp_path / "doc.txt").read_text(encoding="utf-8") == "версия 1"


def test_undo_skips_new_files_and_identical_writes(undo_env):
    registry, tmp_path = undo_env
    # A brand-new file has no previous version — nothing to journal.
    run_tool(registry, "write_file", {"path": "новый.txt", "content": "создан"}, tmp_path)
    # Writing identical content — no change, no journal entry.
    run_tool(registry, "write_file", {"path": "новый.txt", "content": "создан"}, tmp_path)
    result = run_tool(registry, "undo_edit", {}, tmp_path)
    assert "Журнал пуст" in result


def test_undo_binary_and_big_files_not_journaled(undo_env):
    registry, tmp_path = undo_env
    (tmp_path / "bin.dat").write_bytes(b"\0" * 100)
    run_tool(registry, "write_file", {"path": "bin.dat", "content": "замена"}, tmp_path)
    assert "Журнал пуст" in run_tool(registry, "undo_edit", {}, tmp_path)


def test_undo_outside_workdir_needs_approval(tmp_path):
    configure_undo(tmp_path / "undo", tmp_path / "undo.jsonl")
    registry = build_registry()
    outside = tmp_path.parent / "вне.txt"
    outside.write_text("внешний", encoding="utf-8")
    registry.execute("write_file", {"path": str(outside), "content": "переписано"}, tmp_path)
    # The registry itself executes (execute does not gate); the TOOL decides:
    from reeve.tools.files import undo_edit

    need = undo_edit.approval({}, tmp_path)
    assert need is not None and "восстановить файл вне.txt" in need.description


def test_undo_activation_off_by_default(tmp_path):
    registry = build_registry()
    (tmp_path / "ф.txt").write_text("было", encoding="utf-8")
    registry.execute("write_file", {"path": "ф.txt", "content": "стало"}, tmp_path)
    assert "Журнал пуст" in run_tool(registry, "undo_edit", {}, tmp_path)
