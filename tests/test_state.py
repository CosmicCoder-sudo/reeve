"""StateStore and the `reeve model` command (model override precedence)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import reeve.cli as cli
from reeve.config import load_settings
from reeve.state import StateStore

runner_cli = CliRunner()


def _env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("REEVE_API_KEY", "k")
    monkeypatch.setenv("REEVE_BASE_URL", "https://x/v1")
    monkeypatch.delenv("REEVE_MODEL", raising=False)
    (tmp_path / "config.toml").write_text("", encoding="utf-8")


def test_state_store_roundtrip_and_reset(tmp_path):
    state = StateStore(tmp_path / "state.json")
    assert state.model_override() == ""
    state.set_model("deepseek-flash")
    assert StateStore(tmp_path / "state.json").model_override() == "deepseek-flash"  # reload
    state.reset_model()
    assert state.model_override() == ""


def test_state_model_precedence_env_beats_state(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    state = StateStore()
    assert load_settings().model == ""  # nothing anywhere
    state.set_model("deepseek-flash")
    assert load_settings().model == "deepseek-flash"  # state applies
    monkeypatch.setenv("REEVE_MODEL", "yandexgpt")
    assert load_settings().model == "yandexgpt"  # env wins


def test_model_command_show_set_reset(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    shown = runner_cli.invoke(cli.app, ["model"])
    assert shown.exit_code == 0 and "по умолчанию" in shown.output

    picked = runner_cli.invoke(cli.app, ["model", "deepseek-flash"])
    assert picked.exit_code == 0 and "deepseek-flash" in picked.output
    assert StateStore().model_override() == "deepseek-flash"
    assert load_settings().model == "deepseek-flash"

    again = runner_cli.invoke(cli.app, ["model"])
    assert "переопределение" in again.output

    reset = runner_cli.invoke(cli.app, ["model", "--reset"])
    assert reset.exit_code == 0
    assert StateStore().model_override() == ""


def test_model_command_validates_against_available(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    (tmp_path / "config.toml").write_text(
        "[models]\navailable = [\"yandexgpt\", \"deepseek-flash\"]\n", encoding="utf-8"
    )
    bad = runner_cli.invoke(cli.app, ["model", "gpt-99"])
    assert bad.exit_code != 0 and "Модели «gpt-99» нет" in bad.output
    good = runner_cli.invoke(cli.app, ["model", "yandexgpt"])
    assert good.exit_code == 0
    # REEVE_MODEL set in the environment overrides the state record — the
    # command must warn instead of pretending the switch took effect.
    monkeypatch.setenv("REEVE_MODEL", "yandexgpt")
    warned = runner_cli.invoke(cli.app, ["model", "deepseek-flash"])
    assert "сильнее" in warned.output
