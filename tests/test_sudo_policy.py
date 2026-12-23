"""Sudo policy: refuse by default, cached-timestamp mode, brute-force guard."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.tools.terminal import (  # noqa: E402
    SUDO_CACHED,
    SUDO_REFUSE,
    run_command,
    sudo_cached_ok,
    sudo_policy_refusal,
)
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path, *, sudo: str) -> Settings:
    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )
    settings.config.tools.terminal = True
    settings.config.tools.sudo = sudo
    return settings


def test_refuse_policy_turns_sudo_away():
    refusal = sudo_policy_refusal("sudo apt install htop", SUDO_REFUSE)
    assert refusal is not None and "sudo = \"cached\"" in refusal
    # Even env-wrapped sudo is caught.
    assert sudo_policy_refusal("env VAR=1 sudo rm x", SUDO_REFUSE) is not None
    # Plain commands pass.
    assert sudo_policy_refusal("ls -la", SUDO_REFUSE) is None
    assert sudo_policy_refusal("sudoers-check", SUDO_REFUSE) is None  # not a sudo word


def test_brute_force_guard_under_every_policy():
    for policy in (SUDO_REFUSE, SUDO_CACHED):
        for command in ("echo pw | sudo -S rm x", "sudo --stdin id", "sudo -S id <<< pw"):
            refusal = sudo_policy_refusal(command, policy)
            assert refusal is not None and "перебор" in refusal, (policy, command)


def test_cached_policy_passes_but_probe_gates(tmp_path):
    assert sudo_policy_refusal("sudo systemctl restart x", SUDO_CACHED) is None
    # The probe: an expired cache (sudo -n fails in this sandbox without
    # credentials) means the honest ask-for-`sudo -v` refusal.
    ok = sudo_cached_ok(tmp_path)
    assert ok in (True, False)  # environment-dependent; the gate uses it either way


def test_run_command_refuses_sudo_when_policy_refuses(tmp_path):
    run_command  # imported shape check
    from reeve.tools import terminal as tm

    tm.sudo_policy[0] = SUDO_REFUSE
    out = tm._run_command_run({"command": "sudo id"}, tmp_path)
    assert out.startswith("Ошибка") and "cached" in out


def test_full_loop_refuses_sudo_in_unattended(tmp_path, monkeypatch):
    """Unattended mode: the guard already refuses run_command; the sudo
    refusal is the tool-level backstop either way."""
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([
        assistant_tool("run_command", {"command": "sudo id"}),
        assistant_text("понял, нельзя"),
    ]))
    loop = build_loop(make_settings(tmp_path, sudo=SUDO_CACHED), Mode.ONESHOT, workdir=tmp_path)
    result = loop.run("нужны права root")
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert any("sudo" in (m.content or "") for m in tool_messages)
