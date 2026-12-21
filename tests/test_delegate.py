"""delegate_task: fresh-context subagent, budget, honest failures, usage fold."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.providers.base import Usage  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path, *, delegation_limit: int = 8) -> Settings:
    config = Config()
    config.agent.delegation_iterations_limit = delegation_limit
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def test_delegate_runs_child_and_folds_usage(tmp_path, monkeypatch):
    """Parent delegates → child finishes → result text + token fold."""
    child_usage = Usage(input_tokens=50, output_tokens=20, total_tokens=70, reported=True)
    providers = [
        FakeProvider(
            [
                assistant_tool(
                    "delegate_task",
                    {"task": "собери сводку"},
                    usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True),
                ),
                assistant_text(
                    "готово",
                    usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True),
                ),
            ]
        ),
        FakeProvider([assistant_text("результат ребёнка", usage=child_usage)]),
    ]
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: providers.pop(0))
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("сделай сводку")
    assert result.completed is True
    # The parent's last message is its final text; the child's answer fed
    # the tool slot before it.
    assert result.api_calls == 3  # parent 2 + child 1
    assert result.usage.total_tokens == 15 + 15 + 70
    assert result.usage.output_tokens == 5 + 5 + 20


def test_delegate_child_hits_budget_and_reports_honestly(tmp_path, monkeypatch):
    providers = [
        FakeProvider(
            [
                assistant_tool("delegate_task", {"task": "долгая работа"}),
                assistant_text("ладно, обойдусь"),
            ]
        ),
        FakeProvider([assistant_tool("list_files", {"path": "."})], repeat_last=True),
    ]
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: providers.pop(0))
    loop = build_loop(make_settings(tmp_path, delegation_limit=2), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("делегируй")
    assert result.completed is True
    denial = None
    for message in reversed(loop._transcript):
        if message.role == "tool" and "лимит итераций" in (message.content or ""):
            denial = message.content
            break
    assert denial is not None


def test_delegate_child_has_no_delegate_tool(tmp_path, monkeypatch):
    """Depth 1: the child never sees delegate_task in its schemas."""
    seen: list[list[str]] = []

    class RecordingChild(FakeProvider):
        def complete(self, messages, tools=None, **kwargs):
            if tools is not None:
                seen.append(sorted(call["function"]["name"] for call in tools))
            return super().complete(messages, tools, **kwargs)

    providers = [
        FakeProvider(
            [
                assistant_tool("delegate_task", {"task": "проверь"}),
                assistant_text("принял"),
            ]
        ),
        RecordingChild([assistant_text("без вложенности")]),
    ]
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: providers.pop(0))
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    loop.run("делегируй проверку")
    assert seen and "delegate_task" not in seen[0]


def provider_messages(loop):
    return loop._transcript
