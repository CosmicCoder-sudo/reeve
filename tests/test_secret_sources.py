"""Secret sources: keys resolved from the owner's tools (offline).

`printf` stands in for 1Password/pass/Bitwarden — real argv commands,
no shell, no network.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from test_telegram import make_settings  # noqa: E402

from reeve.config import Config, SecretEntry, resolve_secret_sources  # noqa: E402
from reeve.core.redact import Redactor, collect_secrets  # noqa: E402

runner = CliRunner()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("REEVE_TEST_SECRET", raising=False)


def make_config(*entries) -> Config:
    config = Config()
    config.secrets.entries = [
        SecretEntry(**item) if isinstance(item, dict) else item for item in entries
    ]
    return config


def test_resolution_fills_a_missing_var(monkeypatch):
    config = make_config({"name": "REEVE_TEST_SECRET", "command": "printf 'sv-key-000123'"})
    values, problems = resolve_secret_sources(config)
    assert problems == []
    assert values == {"REEVE_TEST_SECRET": "sv-key-000123"}
    assert os.getenv("REEVE_TEST_SECRET") == "sv-key-000123"


def test_explicit_env_keeps_the_source_idle(monkeypatch):
    monkeypatch.setenv("REEVE_TEST_SECRET", "explicit-value")
    config = make_config({"name": "REEVE_TEST_SECRET", "command": "printf 'from-source'"})
    values, problems = resolve_secret_sources(config)
    assert values == {} and problems == []
    assert os.getenv("REEVE_TEST_SECRET") == "explicit-value"


def test_explicit_env_file_keeps_the_source_idle(monkeypatch):
    config = make_config({"name": "REEVE_TEST_SECRET", "command": "printf 'from-source'"})
    values, problems = resolve_secret_sources(config, env_vars={"REEVE_TEST_SECRET": "from-dotenv"})
    assert values == {} and problems == []


def test_failed_source_warns_and_leaves_unset(monkeypatch):
    config = make_config({"name": "REEVE_TEST_SECRET", "command": "false"})
    values, problems = resolve_secret_sources(config)
    assert values == {}
    assert any("REEVE_TEST_SECRET" in p and "код выхода 1" in p for p in problems)
    assert os.getenv("REEVE_TEST_SECRET") is None


def test_empty_output_is_a_problem(monkeypatch):
    config = make_config({"name": "REEVE_TEST_SECRET", "command": "true"})
    values, problems = resolve_secret_sources(config)
    assert values == {} and any("пустую строку" in p for p in problems)


def test_oversized_output_is_a_problem(monkeypatch):
    command = 'python3 -c "print(\'x\' * 70000)"'
    config = make_config({"name": "REEVE_TEST_SECRET", "command": command})
    values, problems = resolve_secret_sources(config)
    assert values == {} and any("слишком большой" in p for p in problems)


def test_missing_tool_and_timeout_are_named(monkeypatch):
    config = make_config({"name": "REEVE_TEST_SECRET", "command": "reeve-no-such-tool-xyz"})
    _, problems = resolve_secret_sources(config)
    assert any("инструмент не найден" in p for p in problems)
    config2 = make_config({"name": "REEVE_TEST_SECRET", "command": "sleep 5", "timeout_seconds": 1})
    _, problems2 = resolve_secret_sources(config2)
    assert any("таймаут" in p for p in problems2)


def test_quoted_command_argv(tmp_path):
    # quotes carry a path-like argument — shlex, no shell
    script = tmp_path / "fake-vault.py"
    script.write_text("import sys; print('quoted-key-4567', sys.argv[1])", encoding="utf-8")
    config = make_config({"name": "REEVE_TEST_SECRET", "command": f'python3 "{script}" "op://Vault/Item"'})
    values, problems = resolve_secret_sources(config)
    assert problems == []
    assert values["REEVE_TEST_SECRET"] == "quoted-key-4567 op://Vault/Item"


def test_load_settings_carries_the_value(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n'
        '[[secrets.entries]]\nname = "REEVE_API_KEY"\ncommand = "printf sv-key-99001122"\n',
        encoding="utf-8",
    )
    # no .env: the key comes from the source
    from reeve.config import load_settings

    settings = load_settings(tmp_path / "config.toml")
    assert settings.api_key == "sv-key-99001122"  # take() found it via os.environ
    assert settings.secret_sources == {"REEVE_API_KEY": "sv-key-99001122"}


def test_sourced_value_is_redacted_from_egress():
    settings = make_settings(Path("/tmp"))
    settings.secret_sources = {"DADATA_API_TOKEN": "sv-live-token-987654"}
    redactor = Redactor(
        collect_secrets(
            settings.api_key,
            settings.telegram_bot_token,
            *settings.secret_sources.values(),
        )
    )
    text = redactor.redact_text("Токен: sv-live-token-987654 — не показывай его")
    assert "sv-live-token-987654" not in text
    assert "Токен:" in text


def test_doctor_reports_entries_without_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n'
        '[[secrets.entries]]\nname = "REEVE_API_KEY"\ncommand = "printf sv-key-00045678"\n',
        encoding="utf-8",
    )
    from reeve.cli import app

    result = runner.invoke(app, ["doctor", "--config", str(tmp_path / "config.toml")])
    assert "Секрет REEVE_API_KEY" in result.output
    assert "sv-key-00045678" not in result.output  # masked
