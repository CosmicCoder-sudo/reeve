"""Tests for configuration loading (config.toml + .env)."""

from __future__ import annotations

import pytest

from reeve.config import (
    Config,
    ConfigError,
    default_storage_path,
    find_config_path,
    load_settings,
    parse_env_file,
)


def test_parse_env_file_basic():
    text = "\n".join(
        [
            "# комментарий",
            "REEVE_API_KEY=abc123",
            "export REEVE_BASE_URL=https://example.com/v1",
            'REEVE_MODEL="yandexgpt"',
            "",
            "=novalue",
            "NOKV",
        ]
    )
    assert parse_env_file(text) == {
        "REEVE_API_KEY": "abc123",
        "REEVE_BASE_URL": "https://example.com/v1",
        "REEVE_MODEL": "yandexgpt",
    }


def test_load_settings_from_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REEVE_API_KEY", raising=False)
    monkeypatch.delenv("REEVE_BASE_URL", raising=False)
    monkeypatch.delenv("REEVE_MODEL", raising=False)
    (tmp_path / "config.toml").write_text(
        '[provider]\nname = "yandex-ai-studio"\n'
        "[agent]\niterations_limit = 5\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=secret\n"
        "REEVE_BASE_URL=https://api.example.com/v1\n"
        "REEVE_MODEL=yandexgpt\n",
        encoding="utf-8",
    )
    settings = load_settings()
    assert settings.config.provider.name == "yandex-ai-studio"
    assert settings.config.agent.iterations_limit == 5
    assert settings.api_key == "secret"
    assert settings.base_url == "https://api.example.com/v1"
    assert settings.model == "yandexgpt"
    assert settings.missing_env() == []


def test_environment_overrides_env_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("REEVE_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("REEVE_API_KEY", "from-shell")
    settings = load_settings()
    assert settings.api_key == "from-shell"


def test_missing_env_listed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()
    assert settings.missing_env() == ["REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"]


def test_explicit_missing_config_raises(tmp_path):
    with pytest.raises(ConfigError, match="не найден"):
        find_config_path(tmp_path / "no-such.toml")


def test_broken_toml_raises(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text("[broken", encoding="utf-8")
    with pytest.raises(ConfigError, match="config.toml"):
        load_settings()


def test_workdir_resolution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = load_settings()
    # Empty setting → the current folder.
    assert settings.resolve_workdir() == tmp_path.resolve()
    # The explicit argument wins over everything.
    assert settings.resolve_workdir("~/reewd").name == "reewd"
    # The value from config.toml.
    custom = Config.model_validate({"agent": {"workdir": str(tmp_path / "biz")}})
    from reeve.config import Settings

    s2 = Settings(config=custom, config_path=None, env_path=None, api_key="", base_url="", model="")
    assert s2.resolve_workdir() == (tmp_path / "biz").resolve()


def test_default_storage_path_uses_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_storage_path() == tmp_path / "reeve" / "reeve.sqlite3"


def test_unknown_config_keys_ignored(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(
        '[provider]\nname = "x"\nfuture_section = 1\n',
        encoding="utf-8",
    )
    assert load_settings().config.provider.name == "x"


def test_load_without_files(tmp_path, monkeypatch):
    """Loading must not fail without .env and config.toml (doctor needs this)."""
    monkeypatch.setenv("HOME", str(tmp_path))  # isolate from the real user config
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REEVE_API_KEY", raising=False)
    monkeypatch.delenv("REEVE_BASE_URL", raising=False)
    monkeypatch.delenv("REEVE_MODEL", raising=False)
    settings = load_settings()
    assert settings.config_path is None
    assert settings.env_path is None
    assert settings.missing_env() == ["REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"]


def test_resolve_storage_path_explicit_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = load_settings()
    assert settings.resolve_storage_path(tmp_path / "custom.db") == (tmp_path / "custom.db").resolve()
