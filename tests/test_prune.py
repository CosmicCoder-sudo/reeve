"""Proactive prune: deterministic trimming, archive roundtrip, loop wiring."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.prune import PrunePolicy, prune_transcript  # noqa: E402
from reeve.providers.base import ChatMessage, ToolCallData  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402
from reeve.storage import Storage  # noqa: E402


def _big(n: int = 9000) -> str:
    return "W" * n


def _transcript() -> list[ChatMessage]:
    messages = [ChatMessage(role="system", content="sys")]
    for index in range(4):
        messages.append(
            ChatMessage(
                role="assistant",
                content=None,
                tool_calls=[ToolCallData(id=f"c{index}", name="read_file", arguments={"path": f"f{index}"})],
            )
        )
        messages.append(ChatMessage(role="tool", content=_big(), tool_call_id=f"c{index}"))
    messages.append(ChatMessage(role="assistant", content="итог"))
    return messages


def test_prune_replaces_old_results_and_archives_originals(tmp_path):
    messages = _transcript()
    # len=10, keep_recent=4 → tail (a2,t2,a3,t3) protected; the two oldest
    # identical results are prunable: the first archives, the second dedups.
    out = prune_transcript(messages, PrunePolicy(trigger_tokens=500, keep_recent=4, min_reclaim_tokens=10), tmp_path / "pruned")
    assert out is not None and len(out) == len(messages)
    assert "полный результат сохранён" in out[2].content  # first old copy → archive stub
    assert "дубликат результата" in out[4].content  # second old copy → dedup stub
    assert out[6].content == _big() and out[8].content == _big()  # tail intact
    archives = list((tmp_path / "pruned").glob("*.txt"))
    assert len(archives) == 1
    assert archives[0].read_text(encoding="utf-8") == _big()
    assert messages[2].content == _big()  # input never mutated


def test_prune_dedups_identical_results(tmp_path):
    # Three identical results, tail keeps the last group → the first old
    # copy archives, the second collapses onto it (dedup, not archive).
    messages = [ChatMessage(role="system", content="s")]
    for index in range(3):
        messages.append(
            ChatMessage(
                role="assistant",
                content=None,
                tool_calls=[ToolCallData(id=f"d{index}", name="web_search", arguments={"q": "x"})],
            )
        )
        messages.append(ChatMessage(role="tool", content=_big(), tool_call_id=f"d{index}"))
    out = prune_transcript(messages, PrunePolicy(trigger_tokens=100, keep_recent=2, min_reclaim_tokens=10), tmp_path / "p")
    assert out is not None
    assert "полный результат сохранён" in out[2].content  # first old copy → archive
    assert "дубликат результата" in out[4].content  # second old copy → dedup stub
    assert out[6].content == _big()  # the tail group stays whole


def test_prune_hysteresis_and_off_switch(tmp_path):
    messages = _transcript()
    assert prune_transcript(messages, PrunePolicy(trigger_tokens=0), tmp_path / "p") is None
    assert prune_transcript(messages, PrunePolicy(trigger_tokens=500, min_reclaim_tokens=999_999), tmp_path / "p") is None


def test_prune_keeps_tail_whole(tmp_path):
    messages = _transcript()
    # keep_recent covers the entire dialog minus the system message.
    out = prune_transcript(messages, PrunePolicy(trigger_tokens=500, keep_recent=9, min_reclaim_tokens=10), tmp_path / "p")
    assert out is None  # nothing outside the tail → nothing to prune


def test_loop_prunes_before_second_turn(tmp_path, monkeypatch):
    settings = Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")
    settings.config.context.prune_tokens = 200
    settings.config.context.keep_recent = 2
    big = _big()
    (tmp_path / "big.txt").write_text(big, encoding="utf-8")
    provider = FakeProvider(
        [
            assistant_tool("read_file", {"path": "big.txt"}),
            assistant_text("прочитал"),
            assistant_text("продолжаю"),
        ]
    )
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    storage = Storage(tmp_path / "s.sqlite3")
    from reeve.core.prompt import build_system_prompt
    from reeve.tools import build_registry

    registry = build_registry()
    loop = AgentLoopWithPrune(provider=provider, registry=registry, gate=ApprovalGate(Mode.ONESHOT), storage=storage,
                              system_prompt=build_system_prompt(tmp_path, registry), workdir=tmp_path,
                              prune_policy=PrunePolicy(trigger_tokens=200, keep_recent=2, min_reclaim_tokens=10))
    loop.run("прочитай большой файл")
    loop.run("что дальше?")
    # Turn 1 took two provider calls (tool + final); the second turn's
    # prompt is provider.calls[2] — it must contain the stub, not the text.
    second_call = provider.calls[2]
    tool_messages = [m for m in second_call if m.role == "tool"]
    assert any("полный результат сохранён" in (m.content or "") for m in tool_messages)
    assert not any(m.content == big for m in tool_messages)
    # The audit trail keeps the full text.
    stored = storage.get_tool_events(loop.session_id)
    assert any(ev.result == big for ev in stored)


def AgentLoopWithPrune(**kwargs):
    from reeve.core.loop import AgentLoop

    return AgentLoop(**kwargs)
