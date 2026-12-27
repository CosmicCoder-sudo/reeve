"""Per-job notepad: durable cursors a scheduled job carries across its
runs — written through the CLI (the terminal tool offers it to the
model), injected into every run's prompt, capped, and dying with the job."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))

from reeve.cli import app  # noqa: E402
from reeve.scheduler.notepad import (  # noqa: E402
    MAX_JOB_TOTAL_BYTES,
    MAX_KEY_CHARS,
    MAX_VALUE_BYTES,
    JobNotepad,
    NotepadError,
    injection_block,
    notepad_path_for,
)


def out(result) -> str:
    return result.output


# ------------------------------------------------------------------ the store

def test_set_get_delete_and_persistence(tmp_path):
    path = notepad_path_for(tmp_path / "jobs.json")
    assert path.name == "jobs.notepad.json"
    notepad = JobNotepad(path)
    notepad.set("утро", "cursor", "2026-01-01T09:00")
    notepad.set("утро", "последний файл", "a.txt")
    assert notepad.notes("утро") == {"cursor": "2026-01-01T09:00", "последний файл": "a.txt"}
    # A fresh instance over the same file sees the same notes.
    assert JobNotepad(path).notes("утро") == notepad.notes("утро")
    # Another job does not see them.
    assert JobNotepad(path).notes("вечер") == {}
    assert notepad.delete("утро", "cursor") is True
    assert notepad.delete("утро", "cursor") is False
    assert notepad.notes("утро") == {"последний файл": "a.txt"}


def test_clear_removes_the_job_whole(tmp_path):
    notepad = JobNotepad(notepad_path_for(tmp_path / "jobs.json"))
    notepad.set("утро", "a", "1")
    notepad.set("утро", "b", "2")
    notepad.set("вечер", "a", "3")
    assert notepad.clear("утро") == 2
    assert notepad.clear("утро") == 0
    assert notepad.notes("вечер") == {"a": "3"}


def test_caps_raise_and_leave_the_file_untouched(tmp_path):
    path = notepad_path_for(tmp_path / "jobs.json")
    notepad = JobNotepad(path)
    notepad.set("утро", "хороший", "значение")
    snapshot = path.read_text(encoding="utf-8")
    with pytest.raises(NotepadError):
        notepad.set("утро", "ключ" * 100, "v")  # longer than MAX_KEY_CHARS
    with pytest.raises(NotepadError):
        notepad.set("утро", "к", "х" * (MAX_VALUE_BYTES + 1))
    with pytest.raises(NotepadError):
        notepad.set("утро", "  ", "v")  # a blank key
    assert path.read_text(encoding="utf-8") == snapshot
    assert "хороший" in notepad.notes("утро")


def test_the_job_total_budget_is_a_hard_ceiling(tmp_path):
    notepad = JobNotepad(notepad_path_for(tmp_path / "jobs.json"))
    for index in range(5):  # five 13k values fit (under the per-value cap)
        notepad.set("утро", f"большой-{index}", "x" * 13_000)
    with pytest.raises(NotepadError):
        notepad.set("утро", "ещё", "x" * 13_000)  # together over the job budget
    assert len(notepad.notes("утро")) == 5


def test_injection_block_teaches_the_mechanism():
    empty = injection_block("утро", {})
    assert "Блокнот задания" in empty and 'reeve jobs notepad "утро" set' in empty
    filled = injection_block("утро", {"cursor": "42", "файл": "a.txt"})
    assert "cursor: 42" in filled and "файл: a.txt" in filled
    assert 'set ключ значение' in filled


# ------------------------------------------------------------------- the CLI

runner = CliRunner()


@pytest.fixture()
def env_file(tmp_path, monkeypatch):
    """A self-contained settings file: no ambient REEVE_* vars in the result."""
    monkeypatch.delenv("REEVE_API_KEY", raising=False)
    monkeypatch.delenv("REEVE_BASE_URL", raising=False)
    monkeypatch.delenv("REEVE_MODEL", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / "test.env"
    path.write_text(
        "REEVE_API_KEY=k\nREEVE_BASE_URL=https://x/v1\nREEVE_MODEL=m\n", encoding="utf-8"
    )
    return ["--env-file", str(path)]


def test_cli_set_get_delete(tmp_path, env_file):
    result = runner.invoke(app, ["jobs", "notepad", "утро", "set", "cursor", "42", *env_file])
    assert result.exit_code == 0, result.output
    assert "Сохранено" in out(result)
    assert "42" in out(runner.invoke(app, ["jobs", "notepad", "утро", "get", "cursor", *env_file]))
    assert runner.invoke(app, ["jobs", "notepad", "утро", "get", "нет", *env_file]).exit_code != 0
    assert runner.invoke(app, ["jobs", "notepad", "утро", "delete", "cursor", *env_file]).exit_code == 0
    assert runner.invoke(app, ["jobs", "notepad", "утро", "delete", "cursor", *env_file]).exit_code != 0


def test_cli_rejects_oversized_value(tmp_path, env_file):
    result = runner.invoke(
        app, ["jobs", "notepad", "утро", "set", "большой", "х" * (MAX_VALUE_BYTES + 1), *env_file]
    )
    assert result.exit_code != 0
    assert "байт" in out(result)


def test_cli_rejects_unknown_action(tmp_path, env_file):
    result = runner.invoke(app, ["jobs", "notepad", "утро", "стирать", *env_file])
    assert result.exit_code != 0
    assert "set | get | delete | clear" in out(result)
