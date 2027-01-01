"""Plan mode: the plan comes before the doing (offline).

A frozen turn offers no tool schemas; a hallucinated call is refused
without execution; the next normal turn follows the plan already in
the transcript.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.cli import app  # noqa: E402
from reeve.core.loop import PLAN_DIRECTIVE, AgentLoop  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402

runner = CliRunner()


def make_loop(tmp_path, provider, *, mode=Mode.ONESHOT) -> AgentLoop:
    registry = build_registry()
    return AgentLoop(
        provider=provider, registry=registry,
        gate=ApprovalGate(mode), storage=Storage(tmp_path / "s.sqlite3"),
        system_prompt="тест", workdir=tmp_path,
    )


def test_plan_turn_offers_no_tools(tmp_path):
    provider = FakeProvider([assistant_text("План: шаг 1, шаг 2.")])
    loop = make_loop(tmp_path, provider)
    result = loop.run("разбери проект", plan_only=True)
    assert result.completed
    # the convention: no tools ride the request at all (or None → None)
    assert provider.last_tools is None


def test_normal_turn_still_offers_tools(tmp_path):
    provider = FakeProvider([assistant_text("готово")])
    loop = make_loop(tmp_path, provider)
    loop.run("просто так")
    assert provider.last_tools is not None and len(provider.last_tools) > 0


def test_hallucinated_call_is_refused_without_execution(tmp_path):
    probe = tmp_path / "probe.txt"
    provider = FakeProvider(
        [
            assistant_tool("write_file", {"path": "probe.txt", "content": "исполнено"}),
            assistant_text("План: пропустить исполнение."),
        ]
    )
    loop = make_loop(tmp_path, provider)
    result = loop.run("задача", plan_only=True)
    assert result.completed
    assert not probe.exists()  # the call never ran
    # the refusal rode back to the model as a tool result
    tool_messages = [m for m in provider.last_messages if m.role == "tool"]
    assert tool_messages and "режим плана" in tool_messages[-1].content


def test_next_normal_turn_follows_the_plan(tmp_path):
    provider = FakeProvider(
        [assistant_text("План: один шаг."), assistant_text("План выполнен.")]
    )
    loop = make_loop(tmp_path, provider)
    loop.run("задача", plan_only=True)
    result = loop.run("делай по плану")  # a normal turn: tools are back
    assert result.completed
    assert provider.last_tools is not None


def test_cli_plan_command_reaches_the_provider(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=k\nREEVE_BASE_URL=https://x/v1\nREEVE_MODEL=m\n", encoding="utf-8"
    )
    provider = FakeProvider([assistant_text("План: два шага.")])
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda settings, model=None: provider)
    result = runner.invoke(app, ["chat"], input="/plan перенести сайт на домен\n/exit\n")
    assert result.exit_code == 0, result.output
    assert "План: два шага" in result.output
    sent = provider.last_messages[-1].content or ""
    assert sent.startswith(PLAN_DIRECTIVE)
    assert "перенести сайт" in sent


def test_cli_plan_without_task_prints_hint(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL", "REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[provider]\nname = "test"\n[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=k\nREEVE_BASE_URL=https://x/v1\nREEVE_MODEL=m\n", encoding="utf-8"
    )
    provider = FakeProvider([assistant_text("не должен вызваться")])
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda settings, model=None: provider)
    result = runner.invoke(app, ["chat"], input="/plan\n/exit\n")
    assert result.exit_code == 0
    assert "/plan задача" in result.output
    assert provider.calls == []  # no turn was run on a bare /plan
