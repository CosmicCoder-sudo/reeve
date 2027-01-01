"""The security audit and the narrow --fix (offline).

Every state is arranged by hand in tmp: a loose .env, a git repo
without the ignore, a token-shaped value in config.toml.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from test_telegram import make_settings  # noqa: E402

from reeve.cli import app  # noqa: E402
from reeve.security_audit import apply_fixes, run_audit  # noqa: E402

runner = CliRunner()


def make_audit_settings(tmp_path, *, config_text: str = "", env_exists: bool = True, env_mode: int = 0o600):
    (tmp_path / "config.toml").write_text(
        config_text or f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    if env_exists:
        env = tmp_path / ".env"
        env.write_text("REEVE_API_KEY=test-key-0001\n", encoding="utf-8")
        os.chmod(env, env_mode)
    settings = make_settings(tmp_path)
    settings.config_path = tmp_path / "config.toml"
    settings.env_path = tmp_path / ".env" if env_exists else None
    return settings


def test_tight_env_is_ok(tmp_path):
    settings = make_audit_settings(tmp_path)
    findings = {finding.title: finding for finding in run_audit(settings)}
    assert findings[".env"].level == "ok"
    assert findings["Страж подтверждений"].level == "ok"


def test_missing_env_is_fixable(tmp_path):
    settings = make_audit_settings(tmp_path, env_exists=False)
    findings = {finding.title: finding for finding in run_audit(settings)}
    missing = findings[".env отсутствует"]
    assert missing.level == "info" and missing.fixable
    applied = apply_fixes(settings, ["env-template"])
    assert any(".env создан" in line for line in applied)
    env = tmp_path / ".env"
    assert env.is_file() and "REEVE_API_KEY=" in env.read_text(encoding="utf-8")
    assert not (stat.S_IMODE(env.stat().st_mode) & 0o077)  # the template lands 0600


def test_loose_env_perms_warn_and_fix(tmp_path):
    settings = make_audit_settings(tmp_path, env_mode=0o644)
    findings = {finding.title: finding for finding in run_audit(settings)}
    loose = findings[".env читается чужими"]
    assert loose.level == "warn" and loose.fix_id == "env-perms"
    apply_fixes(settings, ["env-perms"])
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    assert {finding.title: finding for finding in run_audit(settings)}[".env"].level == "ok"


def test_git_repo_without_ignore_fails_and_fixes(tmp_path):
    settings = make_audit_settings(tmp_path)
    (tmp_path / ".git").mkdir()
    findings = {finding.title: finding for finding in run_audit(settings)}
    missing = findings[".env не в .gitignore"]
    assert missing.level == "fail" and missing.fixable
    apply_fixes(settings, ["gitignore-env"])
    assert ".env" in (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert {finding.title: finding for finding in run_audit(settings)}[".gitignore"].level == "ok"


def test_git_repo_with_ignore_is_ok(tmp_path):
    settings = make_audit_settings(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text(".env\n", encoding="utf-8")
    findings = {finding.title: finding for finding in run_audit(settings)}
    assert findings[".gitignore"].level == "ok"


def test_token_shaped_value_in_config_warns(tmp_path):
    settings = make_audit_settings(
        tmp_path,
        config_text=(
            f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "state" / "reeve.sqlite3"}"\n'
            '[extra]\ntoken = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456"\n'
        ),
    )
    findings = {finding.title: finding for finding in run_audit(settings)}
    assert findings["Похоже на секрет в config.toml"].level == "warn"


def test_state_home_perms_warn_and_fix(tmp_path):
    settings = make_audit_settings(tmp_path)
    state_home = tmp_path / "state"
    state_home.mkdir(parents=True, exist_ok=True)
    os.chmod(state_home, 0o755)
    findings = {finding.title: finding for finding in run_audit(settings)}
    assert findings["Папка состояния читается чужими"].level == "warn"
    apply_fixes(settings, ["state-perms"])
    assert stat.S_IMODE(state_home.stat().st_mode) == 0o700


def test_skills_summary_and_dangerous_warning(tmp_path):
    settings = make_audit_settings(tmp_path)
    skills_dir = tmp_path / "state" / "skills" / "safe-helper"
    (skills_dir / "scripts").mkdir(parents=True)
    (skills_dir / "SKILL.md").write_text(
        "---\nname: safe-helper\ndescription: Складывает два числа.\n---\nСкладывай аккуратно.\n",
        encoding="utf-8",
    )
    findings = {finding.title: finding for finding in run_audit(settings)}
    assert findings["Навыки"].level == "ok" and "safe: 1" in findings["Навыки"].detail


def test_audit_command_renders(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_audit_settings(tmp_path)
    result = runner.invoke(app, ["audit", "--config", str(tmp_path / "config.toml")])
    assert result.exit_code == 0, result.output
    assert "Страж подтверждений" in result.output
    assert "Итог" in result.output


def test_audit_command_fix_applies_then_reports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_audit_settings(tmp_path, env_mode=0o644)
    result = runner.invoke(app, ["audit", "--config", str(tmp_path / "config.toml"), "--fix"])
    assert result.exit_code == 0, result.output
    assert "исправлено" in result.output
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600


def test_doctor_fix_applies_before_checks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    make_audit_settings(tmp_path, env_exists=False)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    result = runner.invoke(app, ["doctor", "--config", str(tmp_path / "config.toml"), "--fix"])
    # the fixes ran before the checks; the missing keys still report 2 —
    # that is doctor's honest exit, the fix is what this test is about
    assert "исправлено" in result.output
    assert (tmp_path / ".env").is_file()
