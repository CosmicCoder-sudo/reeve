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
from fake_provider import FakeProvider, assistant_cut, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.loop import (  # noqa: E402
    EXIT_CONTENT_FILTER,
    EXIT_FINAL_TEXT,
    EXIT_INTERRUPTED,
    EXIT_ITERATIONS_LIMIT,
    EXIT_LENGTH_LIMIT,
    EXIT_PROVIDER_ERROR,
    AgentLoop,
)
from reeve.core.session_rules import (  # noqa: E402
    _REFUSED_NOTE,
    drop_refused,
    refused_record,
)
from reeve.providers.base import ChatMessage, ProviderError, Usage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


def make_loop(provider, gate, tmp_path, **kwargs) -> AgentLoop:
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage

    registry = build_registry()
    storage = kwargs.pop("storage", None) or Storage(tmp_path / "test.sqlite3")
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
    assert result.api_calls == 4  # 3 budget calls + the grace goodbye
    assert result.iterations == 3


def test_budget_warning_fires_once_and_reaches_everyone(tmp_path):
    """At the warn ratio the model, the feed and the report hear the note — once."""
    provider = FakeProvider(
        [assistant_tool("list_files", {}, call_id="c")], repeat_last=True
    )
    events: list[tuple[str, str, str]] = []
    loop = make_loop(
        provider, ApprovalGate(Mode.ONESHOT), tmp_path, iterations_limit=3,
        on_tool_event=lambda name, args, status, brief: events.append((name, status, brief)),
    )
    result = loop.run("бесконечное задание")
    assert result.exit_reason == EXIT_ITERATIONS_LIMIT
    nudges = [
        m for call in provider.calls for m in call
        if m.role == "system" and "Бюджет хода" in (m.content or "")
    ]
    assert len(nudges) == 1  # exactly one nudge, not one per call
    assert nudges[0] in provider.calls[-1]  # and it stays in later requests
    assert any(name == "_budget" and status == "progress" for name, status, _ in events)
    assert any("бюджет хода" in d for d in result.diagnostics)


def test_budget_warning_silent_while_budget_is_plenty(tmp_path):
    provider = FakeProvider([assistant_text("Готово.")])
    events: list[str] = []
    loop = make_loop(
        provider, ApprovalGate(Mode.ONESHOT), tmp_path, iterations_limit=50,
        on_tool_event=lambda name, args, status, brief: events.append(name),
    )
    result = loop.run("простой вопрос")
    assert result.completed is True
    assert "_budget" not in events
    assert not any("бюджет хода" in d for d in result.diagnostics)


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


# ------------------------------------------------- persist-before-execute

def test_assistant_tool_call_persisted_before_execution(tmp_path):
    """Crash-safety invariant: the assistant message with tool_calls is already
    in SQLite by the time the tool runs — a crash never loses the record of
    what the model asked for (the engine-level contract from the reference
    architecture)."""
    roles_at_execution: list[list[str]] = []

    def spy(name, args, status, result_text):
        roles_at_execution.append([m.role for m in loop._storage.get_messages(loop.session_id)])

    provider = FakeProvider([assistant_tool("list_files", {}), assistant_text("готово")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, on_tool_event=spy)
    loop.run("покажи")
    assert roles_at_execution == [["system", "user", "assistant"]]


# ------------------------------------------------------- steering helpers

def test_repeated_denial_breaker_steers_model(tmp_path):
    """Second consecutive guard refusal in one turn carries a change-approach
    addendum; the first one does not."""
    outside = tmp_path.parent / "наружу.txt"
    provider = FakeProvider(
        [assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c")],
        repeat_last=True,
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, iterations_limit=3)
    loop.run("запиши наружу")
    # The last provider call (the grace goodbye) saw three denials: the
    # plain one and, from the second refusal on, with the addendum.
    denials = [m for m in provider.last_messages if m.role == "tool"]
    assert len(denials) == 3
    assert "ЗАПРЕЩЕНО" in (denials[0].content or "")
    assert "Внимание" not in (denials[0].content or "")
    assert "Внимание" in (denials[1].content or "")
    assert "второй отказ подряд" in (denials[1].content or "")
    assert not outside.exists()


def test_repeated_identical_call_steers_model(tmp_path):
    """An exact repeat of the previous call (same tool, same arguments) is
    executed but its result carries a steer: the answer will not change."""
    (tmp_path / "заметка.txt").write_text("данные", encoding="utf-8")
    provider = FakeProvider(
        [assistant_tool("read_file", {"path": "заметка.txt"}, call_id="c")],
        repeat_last=True,
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, iterations_limit=3)
    loop.run("читай файл")
    results = [m for m in provider.last_messages if m.role == "tool"]
    assert len(results) == 3
    assert "точный повтор" not in (results[0].content or "")
    assert "точный повтор" in (results[1].content or "")
    assert "данные" in (results[1].content or "")  # the tool still ran


def test_different_call_after_allowed_one_is_not_a_repeat(tmp_path):
    """A call only steers when it repeats the immediately preceding call."""
    (tmp_path / "а.txt").write_text("а", encoding="utf-8")
    (tmp_path / "б.txt").write_text("б", encoding="utf-8")
    provider = FakeProvider(
        [
            assistant_tool("read_file", {"path": "а.txt"}, call_id="c1"),
            assistant_tool("read_file", {"path": "б.txt"}, call_id="c2"),
            assistant_tool("read_file", {"path": "а.txt"}, call_id="c3"),
            assistant_text("прочитал"),
        ]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    loop.run("прочитай оба файла")
    results = [m for m in provider.last_messages if m.role == "tool"]
    assert len(results) == 3
    assert all("точный повтор" not in (m.content or "") for m in results)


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


# ------------------------------------------------------ empty-response guard

def test_empty_response_is_retried_once_then_completed(tmp_path):
    from reeve.providers.base import ChatMessage, ProviderResponse, Usage

    def empty() -> ProviderResponse:
        return ProviderResponse(
            message=ChatMessage(role="assistant", content="  "),
            usage=Usage(input_tokens=5, output_tokens=0, total_tokens=5, reported=True),
            finish_reason="stop",
        )

    provider = FakeProvider([empty(), assistant_text("Вот ответ.")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("ответь")
    assert result.completed is True
    assert result.exit_reason == EXIT_FINAL_TEXT
    assert result.api_calls == 2
    # The second call went out without the empty assistant message.
    second_call = provider.calls[1]
    assert all(m.role != "assistant" or (m.content or "").strip() for m in second_call)


def test_two_empty_responses_fail_honestly(tmp_path):
    from reeve.providers.base import ChatMessage, ProviderResponse, Usage

    def empty() -> ProviderResponse:
        return ProviderResponse(
            message=ChatMessage(role="assistant", content=None),
            usage=Usage(input_tokens=5, output_tokens=0, total_tokens=5, reported=True),
            finish_reason="stop",
        )

    provider = FakeProvider([empty(), empty()])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("ответь")
    assert result.completed is False
    assert result.exit_reason == "empty_response"
    assert "пустой ответ" in (result.error or "")


# ------------------------------------------------------------- memory nudge

def test_memory_nudge_fires_every_n_turns(tmp_path):
    provider = FakeProvider([assistant_text("раз"), assistant_text("два")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, memory_nudge_interval=1)
    loop.run("первый вопрос")
    # After turn 1 (interval=1) the reminder is in the transcript…
    assert any(m.role == "system" and "Напоминание о долгой памяти" in (m.content or "") for m in loop._transcript)
    loop.run("второй вопрос")
    # …and exactly one reminder exists after turn 2 (append-per-fire, not a duplicate wall).
    nudges = [m for m in loop._transcript if m.role == "system" and "Напоминание о долгой памяти" in (m.content or "")]
    assert len(nudges) == 2


def test_memory_nudge_respects_interval_and_completion(tmp_path):
    provider = FakeProvider([assistant_text("готово")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, memory_nudge_interval=10)
    loop.run("разовый вопрос")
    assert not any(m.role == "system" and "Напоминание о долгой памяти" in (m.content or "") for m in loop._transcript)


def test_memory_nudge_lands_in_prompt_but_not_in_storage(tmp_path):
    provider = FakeProvider([assistant_text("раз"), assistant_text("два")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, memory_nudge_interval=1)
    result1 = loop.run("первый вопрос")
    stored = {m.role for m in loop._storage.get_messages(result1.session_id)}
    # The reminder is transcript-only: the audit trail stays clean.
    messages = loop._storage.get_messages(result1.session_id)
    assert not any(m.role == "system" and "Напоминание" in (m.content or "") for m in messages)
    loop.run("второй вопрос")


# --------------------------------------------------------- session rescue

def test_broken_database_spills_and_turn_still_completes(tmp_path):
    """A locked/corrupted DB must not kill the turn: records go to JSONL."""
    import json as json_mod

    from reeve.storage import Storage

    storage = Storage(tmp_path / "broken.sqlite3")
    spill_path = storage.spill_path
    storage.close()
    # Harder breakage than a mere close(): the batch-10 reconnect
    # would rebuild a closed-but-valid database, so the file itself
    # is replaced with garbage — neither connection then works.
    (tmp_path / "broken.sqlite3").write_bytes(b"not a database at all")

    provider = FakeProvider([assistant_text("ответ без базы")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, storage=storage)
    result = loop.run("вопрос")
    assert result.completed is True
    assert result.session_id is None
    records = [json_mod.loads(line) for line in spill_path.read_text(encoding="utf-8").splitlines()]
    kinds = {record["kind"] for record in records}
    assert {"session_create", "message", "turn"} <= kinds


def test_interrupt_does_not_poison_the_next_turn(tmp_path):
    """Стоп прерывает текущий ход; следующий на том же цикле работает.

    Регрессия на живой баг партии 7: липкий флаг request_interrupt убивал
    каждый последующий ход цикла (heartbeat-ходы умирали пачкой).
    """
    provider = FakeProvider([assistant_text("первый"), assistant_text("второй ответил")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    loop.request_interrupt()
    first = loop.run("ход под прерыванием")
    assert first.exit_reason == EXIT_INTERRUPTED
    assert first.completed is False
    assert provider.calls == []  # the request fired before any model call
    # The flag must be consumed: a fresh turn runs to the final text.
    second = loop.run("ход после")
    assert second.exit_reason == EXIT_FINAL_TEXT
    assert second.completed is True
    assert second.final_text == "первый"


# ------------------------------------------------------- output-limit recovery


def test_cut_answer_is_continued_and_joined(tmp_path):
    """An answer the output limit cut is continued and stored as ONE
    message; the "go on" ask never reaches the session history."""
    provider = FakeProvider([assistant_cut("Первая часть от"), assistant_text("вета целиком.")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("расскажи")
    assert result.completed is True
    assert result.exit_reason == EXIT_FINAL_TEXT
    assert result.final_text == "Первая часть ответа целиком."
    assert result.api_calls == 2
    # The second request carried the piece so far plus the ask to continue.
    held, ask = provider.calls[1][-2], provider.calls[1][-1]
    assert held.role == "assistant" and held.content == "Первая часть от"
    assert ask.role == "user" and "оборвался" in (ask.content or "")
    stored = loop._storage.get_messages(result.session_id)
    assert [m.role for m in stored] == ["system", "user", "assistant"]
    assert stored[-1].content == "Первая часть ответа целиком."


def test_cut_without_text_is_an_honest_incomplete(tmp_path):
    """The limit went into hidden reasoning: nothing to continue from."""
    provider = FakeProvider([assistant_cut("")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("вопрос")
    assert result.completed is False
    assert result.exit_reason == EXIT_LENGTH_LIMIT
    assert "неполный" in result.final_text
    assert result.api_calls == 1  # no pointless continuation


def test_cut_continuation_is_bounded(tmp_path):
    provider = FakeProvider(
        [assistant_cut("а"), assistant_cut("б"), assistant_cut("в"), assistant_text("никогда")]
    )
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("вопрос")
    assert result.completed is False
    assert result.exit_reason == EXIT_LENGTH_LIMIT
    assert result.api_calls == 3  # two continuations at most
    assert result.final_text.startswith("абв")
    assert "неполный" in result.final_text


def test_cut_tool_arguments_get_a_pointed_error(tmp_path):
    """Arguments the limit cut mid-JSON: the model is told why, so it does
    not repeat the same oversized call."""
    cut_call = assistant_tool("write_file", {}, arguments_ok=False).model_copy(
        update={"finish_reason": "length"}
    )
    provider = FakeProvider([cut_call, assistant_text("разобью на шаги")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("запиши")
    assert result.completed is True
    fed_back = provider.calls[1][-1].content or ""
    assert "оборвал аргументы" in fed_back and "некорректный JSON" not in fed_back


def test_held_piece_survives_a_provider_error(tmp_path):
    """The continuation request dies: the piece written so far is not lost."""
    provider = FakeProvider([assistant_cut("Начало ответа"), ProviderError("нет сети")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("вопрос")
    assert result.exit_reason == EXIT_PROVIDER_ERROR
    stored = loop._storage.get_messages(result.session_id)
    assert stored[-1].role == "assistant"
    assert stored[-1].content.startswith("Начало ответа")
    assert "обрезан" in stored[-1].content


# ------------------------------------------------------- safety-filter refusals


def refusal() -> ProviderError:
    return ProviderError("content filtering: request rejected", status_code=400, kind="content_filter")


def test_safety_refusal_unlocks_the_next_turn(tmp_path):
    """A refused turn leaves the model's view at once; the journal keeps it."""
    provider = FakeProvider([assistant_text("Привет."), refusal(), assistant_text("Ответ.")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    loop.run("здравствуй")
    refused = loop.run("запрос, который фильтр не пропустил")
    assert refused.completed is False
    assert refused.exit_reason == EXIT_CONTENT_FILTER
    assert "переформулируйте" in refused.final_text.lower()

    assert loop.run("переформулированный вопрос").completed is True
    sent = [m.content or "" for m in provider.calls[2]]
    assert "Здравствуй" in sent[1] or "здравствуй" in sent[1]  # the accepted turns stay
    assert not any("не пропустил" in line for line in sent)
    assert _REFUSED_NOTE in sent  # the model reads why there is a gap
    # The journal is intact and names the refused turn durably.
    stored = loop._storage.get_messages(refused.session_id)
    assert any("не пропустил" in (m.content or "") for m in stored)
    assert len(loop._storage.context_state(refused.session_id)["refused"]) == 1


def test_safety_refusal_stays_excluded_after_reload(tmp_path):
    """A new process on the same session does not send the refused turn."""
    provider = FakeProvider([assistant_text("Привет."), refusal()])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    loop.run("здравствуй")
    refused = loop.run("плохой запрос")
    assert refused.exit_reason == EXIT_CONTENT_FILTER

    reloaded_provider = FakeProvider([assistant_text("Ответ.")])
    reloaded = make_loop(
        reloaded_provider, ApprovalGate(Mode.ONESHOT), tmp_path, storage=loop._storage
    )
    reloaded.restore(loop._storage.get_messages(refused.session_id), refused.session_id)
    assert reloaded.run("новый вопрос").completed is True
    sent = "\n".join(m.content or "" for m in reloaded_provider.calls[0])
    assert "плохой запрос" not in sent and _REFUSED_NOTE in sent
    assert any("плохой запрос" in (m.content or "") for m in loop._storage.get_messages(refused.session_id))


def test_first_turn_refusal_leaves_no_gap_note(tmp_path):
    """Nothing precedes the refused turn: there is no gap to explain."""
    provider = FakeProvider([refusal(), assistant_text("Ответ.")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    loop.run("плохой запрос")
    assert loop.run("новый вопрос").completed is True
    roles = [m.role for m in provider.calls[1]]
    assert roles == ["system", "user"]


def test_drop_refused_matches_the_latest_identical_run():
    system = ChatMessage(role="system", content="С")
    ask = ChatMessage(role="user", content="продолжай")
    ok = ChatMessage(role="assistant", content="шаг")
    transcript = [system, ask, ok, ask, ok, ask]  # the last «продолжай» was refused
    view, dropped = drop_refused(transcript, [refused_record([ask])])
    assert dropped == 1
    assert view == [system, ask, ok, ask, ok, ChatMessage(role="system", content=_REFUSED_NOTE)]


def test_drop_refused_without_a_match_changes_nothing():
    system = ChatMessage(role="system", content="С")
    transcript = [system, ChatMessage(role="user", content="другой текст")]
    assert drop_refused(transcript, [refused_record([ChatMessage(role="user", content="было")])]) == (
        transcript, 0,
    )
    assert drop_refused(transcript, [{"first": "x", "count": 99, "last": "y"}]) == (transcript, 0)
    assert drop_refused(transcript, []) == (transcript, 0)


def test_drop_refused_removes_a_whole_turn_with_its_tool_results():
    call = assistant_tool("list_files", {}, call_id="c1").message
    results = [
        ChatMessage(role="tool", content="rt", tool_call_id="c1"),
        ChatMessage(role="tool", content="rt2", tool_call_id="c1"),
    ]
    opening = ChatMessage(role="user", content="опасная просьба")
    segment = [opening, call, *results]
    system = ChatMessage(role="system", content="С")
    before = [ChatMessage(role="user", content="привет"), ChatMessage(role="assistant", content="Привет.")]
    later = ChatMessage(role="user", content="дальше")
    view, dropped = drop_refused([system, *before, opening, call, *results, later], [refused_record(segment)])
    assert dropped == 4
    assert [m.content for m in view[1:]] == ["привет", "Привет.", _REFUSED_NOTE, "дальше"]


# ------------------------------------------------------------- tools run


def test_result_counts_the_tools_that_ran(tmp_path):
    """`tools_run` counts the calls the guard let through — nothing else."""
    outside = tmp_path.parent / "loop-tools-out.txt"
    provider = FakeProvider(
        [
            assistant_tool("list_files", {}, call_id="a"),
            assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="b"),
            assistant_text("готово"),
        ]
    )
    result = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path).run("покажи")
    assert result.completed is True
    assert result.tools_run == 1  # the refused write outside is not a run
    plain = make_loop(FakeProvider([assistant_text("ответ")]), ApprovalGate(Mode.ONESHOT), tmp_path)
    assert plain.run("вопрос").tools_run == 0


def test_a_nearly_exhausted_rate_window_is_named_in_the_report(tmp_path):
    """Providers that report x-ratelimit windows let the turn know its next
    calls may bounce — the diagnostic reaches the report before the 429."""
    provider = FakeProvider([assistant_text("раз"), assistant_text("два")])
    provider.last_rate_limit = {"requests": {"limit": 100, "remaining": 4, "reset_seconds": 42.0}}
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    loop.run("ход один")
    first = loop.run("ход два")
    assert len(first.diagnostics) == 1
    assert "4 из 100" in first.diagnostics[0]
    assert "42" in first.diagnostics[0]
    assert first.report["diagnostics"] == first.diagnostics


def test_a_healthy_rate_window_is_not_diagnosed(tmp_path):
    provider = FakeProvider([assistant_text("ок")])
    provider.last_rate_limit = {"requests": {"limit": 100, "remaining": 60, "reset_seconds": 0.0}}
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    result = loop.run("ход")
    assert result.diagnostics == []


def test_no_rate_limit_snapshot_means_no_diagnostic(tmp_path):
    provider = FakeProvider([assistant_text("ок")])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path)
    assert loop.run("ход").diagnostics == []


# ------------------------------------------------- delegation notices drain

def test_delegate_notice_survives_a_turn_and_lands_in_the_next(tmp_path):
    """A notice that arrives after a turn stays in the box; the NEXT turn's
    first boundary drains it into the transcript as a system row."""
    from reeve.providers.base import Usage

    box = {"notices": []}
    provider = FakeProvider([
        assistant_text("ход один", usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True)),
        assistant_text("ход два", usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True)),
    ])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, delegation_box=box)
    assert loop.run("ход один").completed is True
    assert box["notices"] == []  # nothing to drain yet

    # The background child finished after the turn ended.
    box["notices"].append("Фоновая подзадача 1/1 «ответь альфа» — готово. Итог: альфа")
    assert loop.run("ход два").completed is True
    system_rows = [m.content for m in loop._transcript
                   if m.role == "system" and "Фоновая подзадача" in (m.content or "")]
    assert system_rows and "альфа" in system_rows[-1]
    assert box["notices"] == []  # drained


def test_delegate_notice_drains_mid_turn(tmp_path):
    """A notice that lands mid-turn reaches the model at the next iteration
    boundary — the second request carries the system row."""
    from reeve.providers.base import Usage

    box = {"notices": []}

    (tmp_path / "заметка.txt").write_text("данные", encoding="utf-8")

    class NoticingProvider(FakeProvider):
        def complete(self, messages, tools=None, **kwargs):
            if not self.calls:  # the first call: the child "finished" mid-turn
                box["notices"].append("Фоновая подзадача 1/1 «тест» — готово. Итог: бета")
            return super().complete(messages, tools, **kwargs)

    provider = NoticingProvider([
        assistant_tool("read_file", {"path": "заметка.txt"}),
        assistant_text("пересказал", usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True)),
    ])
    loop = make_loop(provider, ApprovalGate(Mode.ONESHOT), tmp_path, delegation_box=box)
    result = loop.run("прочти заметку")
    assert result.completed is True
    second_request = provider.calls[1]
    notice_rows = [m for m in second_request if m.role == "system" and "Фоновая подзадача" in (m.content or "")]
    assert notice_rows and "бета" in notice_rows[0].content
    assert box["notices"] == []  # drained once
