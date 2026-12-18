"""Agent-loop tests: fake provider, no network used.

The mandatory scenarios from PROMPT.md: completing on the final text,
stopping at the iteration limit, action refusal in oneshot, confirmation
in interactive; plus feeding tool results back to the model and token
accounting.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.loop import (  # noqa: E402
    EXIT_FINAL_TEXT,
    EXIT_ITERATIONS_LIMIT,
    EXIT_PROVIDER_ERROR,
    AgentLoop,
)
from reeve.providers.base import ProviderError, Usage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


def make_loop(provider, gate, tmp_path, **kwargs) -> AgentLoop:
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage

    registry = build_registry()
    storage = Storage(tmp_path / "test.sqlite3")
    return AgentLoop(
        provider=provider,
        registry=registry,
        gate=gate,
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        **kwargs,
    )


def test_completes_on_final_text(tmp_path):
    provider = FakeProvider([assistant_text("Готово: отчёт в файле.")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("составь отчёт")
    assert result.completed is True
    assert result.exit_reason == EXIT_FINAL_TEXT
    assert result.final_text == "Готово: отчёт в файле."
    assert result.api_calls == 1
    # The first message is the system prompt, the last one — the owner's question.
    sent = provider.calls[0]
    assert sent[0].role == "system"
    assert sent[-1].role == "user"
    assert sent[-1].content == "составь отчёт"


def test_tool_result_fed_back_to_model(tmp_path):
    (tmp_path / "заметка.txt").write_text("содержимое заметки", encoding="utf-8")
    provider = FakeProvider(
        [
            assistant_tool("read_file", {"path": "заметка.txt"}),
            assistant_text("В файле: содержимое заметки"),
        ]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("что в файле?")
    assert result.completed is True
    assert result.api_calls == 2
    tool_message = provider.last_messages[-1]
    assert tool_message.role == "tool"
    assert tool_message.tool_call_id == "call_1"
    assert "содержимое заметки" in (tool_message.content or "")


def test_write_inside_workdir_executed_in_oneshot(tmp_path):
    provider = FakeProvider(
        [
            assistant_tool("write_file", {"path": "план.md", "content": "# План"}),
            assistant_text("Файл создан."),
        ]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("создай файл")
    assert result.completed is True
    assert (tmp_path / "план.md").read_text(encoding="utf-8") == "# План"


# ---------------------------------------------- denial and confirmation

def test_oneshot_denies_outside_write_and_explains(tmp_path):
    outside = tmp_path.parent / "вне.txt"
    provider = FakeProvider(
        [
            assistant_tool("write_file", {"path": str(outside), "content": "x"}),
            assistant_text("Не могу: запрещено."),
        ]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("запиши наружу")
    assert result.completed is True
    assert not outside.exists()  # действие не выполнялось
    denial = provider.last_messages[-1]
    assert denial.role == "tool"
    assert "ЗАПРЕЩЕНО" in (denial.content or "")
    # The denied event landed in storage.
    events = loop._storage.get_tool_events(result.session_id)
    assert events[0].status == "denied"


def test_interactive_asks_and_respects_answer(tmp_path):
    outside = tmp_path.parent / "вне.txt"
    questions: list[str] = []
    for approved, should_exist in ((True, True), (False, False)):
        provider = FakeProvider(
            [
                assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c"),
                assistant_text("Ответ получен."),
            ]
        )
        gate = ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: (questions.append(q) or approved))
        loop = make_loop(provider, gate, tmp_path)
        result = loop.run("запиши наружу")
        assert result.completed is True
        assert outside.exists() is should_exist
        outside.unlink(missing_ok=True)
    assert len(questions) == 2
    assert "вне.txt" in questions[0]


def test_unknown_tool_fed_back(tmp_path):
    provider = FakeProvider(
        [assistant_tool("ракета", {}), assistant_text("Такого инструмента нет.")]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("запусти ракету")
    assert result.completed is True
    assert "неизвестный инструмент" in (provider.last_messages[-1].content or "")


def test_broken_arguments_fed_back(tmp_path):
    provider = FakeProvider(
        [assistant_tool("read_file", {}, arguments_ok=False), assistant_text("Понял, повторю.")]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("читай")
    assert result.completed is True
    assert "некорректный JSON" in (provider.last_messages[-1].content or "")


# ------------------------------------------------------- iteration limit

def test_stops_at_iterations_limit(tmp_path):
    provider = FakeProvider(
        [assistant_tool("list_files", {}, call_id="c")], repeat_last=True
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, iterations_limit=3)
    result = loop.run("бесконечное задание")
    assert result.completed is False
    assert result.exit_reason == EXIT_ITERATIONS_LIMIT
    assert result.api_calls == 3
    assert result.iterations == 3


def test_provider_failure_reported(tmp_path):
    provider = FakeProvider([ProviderError("нет сети")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("вопрос")
    assert result.completed is False
    assert result.exit_reason == EXIT_PROVIDER_ERROR
    assert "нет сети" in (result.error or "")


# ------------------------------------------------------------ token usage

def test_usage_accumulated_across_iterations(tmp_path):
    provider = FakeProvider(
        [
            assistant_tool("list_files", {}, usage=Usage(input_tokens=100, output_tokens=20, total_tokens=120, reported=True)),
            assistant_text("вот список", usage=Usage(input_tokens=150, output_tokens=30, total_tokens=180, reported=True)),
        ]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("покажи файлы")
    assert result.usage.input_tokens == 250
    assert result.usage.output_tokens == 50
    assert result.usage.total_tokens == 300
    report = result.report
    assert report["input_tokens"] == 250
    assert report["completed"] is True
    assert report["model"] == provider.model
    assert report["provider"] == provider.provider_name
    assert report["seconds"] >= 0


# ----------------------------------------------------- storage persistence

def test_session_and_turns_persisted(tmp_path):
    provider = FakeProvider([assistant_text("Ответ.")])
    loop = make_loop(provider, ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True), tmp_path)
    result = loop.run("вопрос")
    assert result.session_id
    assert loop._storage.session_usage(result.session_id)["total_tokens"] == 15
    roles = [m.role for m in loop._storage.get_messages(result.session_id)]
    assert roles == ["system", "user", "assistant"]


def test_on_tool_event_callback_invoked(tmp_path):
    seen: list[tuple[str, str]] = []
    provider = FakeProvider([assistant_tool("list_files", {}), assistant_text("готово")])
    loop = make_loop(
        provider,
        ApprovalGate(Mode.ONESHOT),
        tmp_path,
        on_tool_event=lambda name, args, status, result: seen.append((name, status)),
    )
    loop.run("покажи")
    assert seen == [("list_files", "executed")]


def test_session_continues_across_runs(tmp_path):
    provider = FakeProvider([assistant_text("раз"), assistant_text("два")])
    loop = make_loop(provider, ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True), tmp_path)
    first = loop.run("первый")
    second = loop.run("второй")
    assert first.session_id == second.session_id
    # The second call's history contains the first turn.
    sent = provider.last_messages
    assert [m.role for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1].content == "первый"
    assert sent[-1].content == "второй"


def test_cost_estimated_when_prices_configured(tmp_path):
    provider = FakeProvider([assistant_text("Ответ.", usage=Usage(input_tokens=1_000_000, output_tokens=10_000, total_tokens=1_010_000))])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, price_per_mtokens=(0.27, 1.1))
    result = loop.run("вопрос")
    report = result.report
    assert report["cost_status"] == "estimated"
    # 1M input × $0.27 + 10k output × $1.10 / 1M = $0.281
    assert report["estimated_cost_usd"] == pytest.approx(0.281, abs=1e-6)


def test_cost_unknown_without_prices(tmp_path):
    provider = FakeProvider([assistant_text("Ответ.")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("вопрос")
    assert result.report["estimated_cost_usd"] is None
    assert result.report["cost_status"] == "unknown"
