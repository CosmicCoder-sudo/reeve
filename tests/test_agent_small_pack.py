"""Agent small pack: orphan tool-batch repair, delegation fan-out cap,
grace call after the iteration budget, preflight context overshoot."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.context import CompressionPolicy  # noqa: E402
from reeve.core.loop import EXIT_ITERATIONS_LIMIT, AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.core.session_rules import repair_tool_batch  # noqa: E402
from reeve.providers.base import ChatMessage, ToolCallData  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


def make_loop(provider, gate, tmp_path, **kwargs):
    storage = kwargs.pop("storage", None) or Storage(tmp_path / "sp.sqlite3")
    registry = build_registry()
    return AgentLoop(
        provider=provider,
        registry=registry,
        gate=gate,
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        **kwargs,
    )


# ------------------------------------------------- orphan tool-batch repair


def test_orphan_tool_call_gets_synthetic_row():
    transcript = [
        ChatMessage(role="system", content="С"),
        ChatMessage(role="user", content="задача"),
        ChatMessage(role="assistant", content=None, tool_calls=[
            ToolCallData(id="call_1", name="write_file", arguments={"path": "x"})
        ]),
        # The crash ate the tool result — the next request would be invalid.
    ]
    repaired = repair_tool_batch(transcript)
    assert repaired is not transcript  # a new list
    last = repaired[-1]
    assert last.role == "tool" and last.tool_call_id == "call_1"
    assert "Эффект неизвестен" in last.content  # side-effect tool: honest warning


def test_read_only_orphan_gets_no_effect_notice():
    transcript = [
        ChatMessage(role="assistant", content=None, tool_calls=[
            ToolCallData(id="c2", name="read_file", arguments={"path": "x"})
        ]),
    ]
    repaired = repair_tool_batch(transcript)
    assert "ничего не изменяет" in repaired[-1].content


def test_answered_calls_are_touched_nowhere():
    transcript = [
        ChatMessage(role="assistant", content=None, tool_calls=[
            ToolCallData(id="c1", name="write_file", arguments={})
        ]),
        ChatMessage(role="tool", content="записано", tool_call_id="c1"),
    ]
    assert repair_tool_batch(transcript) is transcript  # nothing orphaned


def test_restore_repairs_orphaned_batch(tmp_path):
    """restore() on a crashed session produces a provider-valid transcript."""
    registry = build_registry()
    storage = Storage(tmp_path / "repair.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="С"))
    storage.add_message(sid, ChatMessage(role="user", content="запиши"))
    storage.add_message(sid, ChatMessage(role="assistant", content=None, tool_calls=[
        ToolCallData(id="cx", name="write_file", arguments={"path": "x", "content": "y"})
    ]))
    loop = AgentLoop(
        provider=FakeProvider([assistant_text("готово")]),
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    loop.restore(storage.get_messages(sid), sid)
    roles = [m.role for m in loop._transcript]
    assert roles[-1] == "tool"  # the synthetic row closes the batch
    result = loop.run("продолжай")
    assert result.completed is True  # the provider accepted the transcript


# ------------------------------------------------------------ grace call


def test_grace_call_after_iteration_budget(tmp_path):
    """When the budget runs out on a tool call, one tools-less call lets
    the model say goodbye — the owner reads where things stand."""
    provider = FakeProvider([
        assistant_tool("list_files", {}),
        assistant_text("Прощание: бюджет исчерпан, файлы перечислены выше."),
    ])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, iterations_limit=1)
    result = loop.run("работай")
    assert result.exit_reason == EXIT_ITERATIONS_LIMIT
    assert result.completed is False  # honest: the budget was exhausted
    assert "Прощание" in result.final_text  # but the goodbye landed


# ------------------------------------------------------------ fan-out cap


def test_delegate_fan_out_cap(tmp_path):
    from reeve.tools.delegate import MAX_CHILDREN_PER_SERIES, build_delegate_task_tool

    class _Settings:
        config = type("C", (), {"kanban": type("K", (), {"enabled": False})()})()

    calls = {"n": 0}

    class _Child:
        def run(self, task):
            calls["n"] += 1

            class R:
                final_text = "готово"
                exit_reason = "final_text"
                usage = type("U", (), {"input_tokens": 0, "output_tokens": 0})()
                api_calls = 1
                session_id = "s"

            return R()

        @property
        def _storage(self):
            return None

    import reeve.runtime

    original = reeve.runtime.build_loop
    reeve.runtime.build_loop = lambda *a, **k: _Child()
    try:
        tool = build_delegate_task_tool(_Settings(), child_enabled=[], record=lambda *a: None)
        for index in range(MAX_CHILDREN_PER_SERIES):
            tool.run({"task": f"задача номер {index}"}, tmp_path)
        overflow = tool.run({"task": "ещё одна задача"}, tmp_path)
    finally:
        reeve.runtime.build_loop = original
    assert calls["n"] == MAX_CHILDREN_PER_SERIES  # the cap stopped the fleet
    assert "бюджет делегирования исчерпан" in overflow


# --------------------------------------------------- preflight overshoot


def test_preflight_overshoot_fails_closed(tmp_path):
    """Estimate over the configured window → honest stop before the call."""
    provider = FakeProvider([])  # no script: a doomed call would crash the test
    registry = build_registry()
    loop = AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=Storage(tmp_path / "pf.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        context_policy=CompressionPolicy(enabled=True, threshold_tokens=10, keep_recent=2),
        context_window_tokens=50,  # tiny window: the prompt cannot fit
    )
    result = loop.run("вопрос")
    assert result.completed is False
    assert result.exit_reason == "context_overshoot"
    assert provider.calls == []  # the doomed request was never paid
