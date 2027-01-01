"""Session export to Markdown: reeve export (offline, local storage only)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.cli import app  # noqa: E402
from reeve.core.loop import AgentLoop  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402

runner = CliRunner()


@pytest.fixture
def configured(tmp_path, monkeypatch):
    """config.toml + .env in tmp; the storage lives in the same folder."""
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        '[provider]\nname = "test"\n'
        f'[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=test-key\n"
        "REEVE_BASE_URL=https://api.test/v1\n"
        "REEVE_MODEL=fake-model\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def session_storage(configured):
    """One finished session in the configured storage: a tool call, an answer."""
    storage = Storage(configured / "reeve.sqlite3")
    probe = configured / "notes.txt"
    probe.write_text("данные", encoding="utf-8")
    provider = FakeProvider(
        [
            assistant_tool("read_file", {"path": str(probe)}),
            assistant_text("Готово: файл прочитан, вот краткая выжимка."),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        registry=build_registry(),
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt="тест",
        workdir=configured,
    )
    result = loop.run("прочитай файл notes.txt")
    assert result.completed
    return configured, result.session_id


def test_export_renders_dialog_and_tool_calls(session_storage):
    configured, session_id = session_storage
    result = runner.invoke(app, ["export", session_id[:8]])
    assert result.exit_code == 0, result.output
    assert "вы ›" in result.output
    assert "Рив ›" in result.output
    assert "read_file" in result.output  # the tool call line
    assert "Готово: файл прочитан" in result.output
    assert "Расход" in result.output and "вызовов API" in result.output


def test_export_writes_a_file(session_storage):
    configured, session_id = session_storage
    out = configured / "диалог.md"
    result = runner.invoke(app, ["export", session_id[:8], "--out", str(out)])
    assert result.exit_code == 0, result.output
    document = out.read_text(encoding="utf-8")
    assert document.startswith("# Диалог Reeve")
    assert "Сессия:" in document and session_id in document
    assert "Готово: файл прочитан" in document


def test_export_missing_session_is_an_honest_error(configured):
    result = runner.invoke(app, ["export", "нет-такого"])
    assert result.exit_code != 0
    assert "не найдена" in result.output
