"""delegate_task: fresh-context subagent, budget, honest failures, usage fold."""

from __future__ import annotations

import json
import sys
import threading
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
    # Children and the loop share THIS storage — never the user's real state.
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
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


# ------------------------------------------------------- batch conveyor

def test_batch_tasks_run_in_order_and_fold_usage(tmp_path, monkeypatch):
    """tasks=[A, B] → parallel children, results in INPUT order, both
    summaries in one tool result, usage folded per child."""
    import reeve.tools.delegate as delegate_mod

    made = []

    class _Child:
        goal = ""

        def run(self, task):
            self.goal = task

            class R:
                final_text = f"итог по: {task}"
                exit_reason = "final_text"
                usage = Usage(input_tokens=10, output_tokens=5, total_tokens=15)
                api_calls = 1
                session_id = f"s{len(made)}"

            return R()

        @property
        def _storage(self):
            return None

    def fake_build(settings, mode, **kwargs):
        child = _Child()
        made.append(child)
        return child

    original = runtime.build_loop
    runtime.build_loop = fake_build
    try:
        tool = delegate_mod.build_delegate_task_tool(
            make_settings(tmp_path), child_enabled=[], record=lambda *a: None
        )
        out = tool.run(
            {"tasks": [{"task": "первая большая задача"}, {"task": "вторая большая задача"}]},
            tmp_path,
        )
    finally:
        runtime.build_loop = original
    assert len(made) == 2
    assert out.index("итог по: первая большая задача") < out.index("итог по: вторая большая задача")
    assert "Батч из 2" in out
    assert "✓" in out


def test_batch_placeholder_goals_refused_before_spend(tmp_path):
    """A batch of placeholder goals («тодо», «task 2», `{file}`) is a
    template the model forgot to expand — refused, zero children built."""
    import reeve.runtime as runtime_mod
    import reeve.tools.delegate as delegate_mod

    built = []
    original = runtime_mod.build_loop
    runtime_mod.build_loop = lambda *a, **k: built.append(1)
    try:
        tool = delegate_mod.build_delegate_task_tool(
            make_settings(tmp_path), child_enabled=[], record=lambda *a: None
        )
        out = tool.run(
            {"tasks": [
                {"task": "разобраться с {file_name} и доложить владельцу"},
                {"task": "вторая самодостаточная задача батча"},
            ]},
            tmp_path,
        )
    finally:
        runtime_mod.build_loop = original
    assert out.startswith("Ошибка") and "заглушку" in out
    assert built == []  # nothing spent


def test_batch_size_cap(tmp_path):
    import reeve.tools.delegate as delegate_mod

    tool = delegate_mod.build_delegate_task_tool(
        make_settings(tmp_path), child_enabled=[], record=lambda *a: None
    )
    out = tool.run(
        {"tasks": [{"task": f"самодостаточная задача номер {i}"} for i in range(5)]},
        tmp_path,
    )
    assert out.startswith("Ошибка") and "не больше 4" in out


def test_single_task_form_still_delegates(tmp_path, monkeypatch):
    """The legacy single `task` shape keeps its answer text."""
    import reeve.tools.delegate as delegate_mod

    class _Child:
        def run(self, task):
            class R:
                final_text = "сольная работа"
                exit_reason = "final_text"
                usage = Usage(input_tokens=0, output_tokens=0, total_tokens=0)
                api_calls = 1
                session_id = "abc12345"

            return R()

        @property
        def _storage(self):
            return None

    original = runtime.build_loop
    runtime.build_loop = lambda *a, **k: _Child()
    try:
        tool = delegate_mod.build_delegate_task_tool(
            make_settings(tmp_path), child_enabled=[], record=lambda *a: None
        )
        out = tool.run({"task": "одиночная задача"}, tmp_path)
    finally:
        runtime.build_loop = original
    assert "Подзадача выполнена (сессия подзадачи: abc12345)" in out
    assert "сольная работа" in out


def test_batch_budget_tail_refuses_overdraw(tmp_path):
    """Series budget 6: after six children a 2-task batch names what is left."""
    import reeve.tools.delegate as delegate_mod

    class _Child:
        def run(self, task):
            class R:
                final_text = "готово"
                exit_reason = "final_text"
                usage = Usage(input_tokens=0, output_tokens=0, total_tokens=0)
                api_calls = 1
                session_id = "s"

            return R()

        @property
        def _storage(self):
            return None

    original = runtime.build_loop
    runtime.build_loop = lambda *a, **k: _Child()
    try:
        tool = delegate_mod.build_delegate_task_tool(
            make_settings(tmp_path), child_enabled=[], record=lambda *a: None
        )
        for index in range(delegate_mod.MAX_CHILDREN_PER_SERIES - 1):
            result = tool.run({"task": f"задача серии номер {index}"}, tmp_path)
            assert not result.startswith("Ошибка: бюджет")
        overdraw = tool.run(
            {"tasks": [
                {"task": "первая задача после бюджета"},
                {"task": "вторая задача после бюджета"},
            ]},
            tmp_path,
        )
    finally:
        runtime.build_loop = original
    assert "в бюджете осталось 1" in overdraw


def test_the_child_is_asked_for_a_structured_report(tmp_path, monkeypatch):
    """The delegated task carries the report contract: the parent reads a
    predictable shape, not a wall of prose."""
    providers = [
        FakeProvider([
            assistant_tool("delegate_task", {"task": "собери сводку"}),
            assistant_text("готово"),
        ]),
        FakeProvider([assistant_text("ИТОГ: сделано")]),
    ]
    seen_child_task: list[str] = []

    real_build = runtime.make_provider

    def factory(settings, model=None):
        provider = providers.pop(0)
        return provider

    def spying_factory(settings, model=None):
        provider = factory(settings, model)
        original_complete = provider.complete

        def complete(messages, tools=None, **kwargs):
            seen_child_task.append(messages[-1].content or "")
            return original_complete(messages, tools, **kwargs)

        provider.complete = complete
        return provider

    monkeypatch.setattr(runtime, "make_provider", spying_factory)
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("делегируй")
    assert result.completed is True
    assert any("Формат итога" in (task or "") and "НЕ УСПЕЛО" in (task or "") for task in seen_child_task)


def test_the_report_names_the_files_the_child_really_wrote(tmp_path, monkeypatch):
    """The file list comes from the write ledger, not from the child's word."""
    child_provider = FakeProvider([
        assistant_tool("write_file", {"path": "итог.md", "content": "готово"}),
        assistant_text("ИТОГ: записал (а ещё тронул секретный.key, но не скажу)"),
    ])
    providers = [
        FakeProvider([
            assistant_tool("delegate_task", {"task": "запиши итог"}),
            assistant_text("готово"),
        ]),
        child_provider,
    ]
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: providers.pop(0))
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("делегируй запись")
    assert result.completed is True
    tool_messages = [m.content for m in loop._transcript if m.role == "tool"]
    report = tool_messages[0]
    assert "итог.md" in report  # the ledger knows
    assert "секретный.key" not in report.split("Файлы подзадачи")[1]  # the claim is not echoed


# ------------------------------------------------------ background mode

def _bg_tool(tmp_path, monkeypatch, notices_box):
    """A delegate tool with the notices box; children run on a fast fake provider."""
    import reeve.runtime as runtime
    from reeve.tools.delegate import build_delegate_task_tool

    monkeypatch.setattr(
        runtime, "make_provider",
        lambda s, model=None: FakeProvider([
            assistant_text("Ответ ребёнка", usage=Usage(input_tokens=5, output_tokens=2, total_tokens=7, reported=True)),
        ]),
    )
    return build_delegate_task_tool(
        make_settings(tmp_path),
        child_enabled=[name for name in runtime.build_registry().names() if name != "delegate_task"],
        record=lambda usage, calls: None,
        scope_box={"loop": None},
        notices_box=notices_box,
    )


def test_background_returns_immediately_and_notices_arrive(tmp_path, monkeypatch):
    """background=true: the tool returns before the children run; the finished
    children's summaries land in the notices box for the loop to drain."""
    from types import SimpleNamespace

    from reeve.providers.base import Usage

    box = {"notices": []}
    tool = _bg_tool(tmp_path, monkeypatch, box)
    # Direct tool call (no loop): background must return immediately.
    result = tool.run(
        {"tasks": [{"task": "ответь словом альфа"}, {"task": "ответь словом бета"}], "background": True},
        tmp_path,
    )
    assert result.startswith("Запущено 2 подзадач В ФОНЕ"), result[:120]
    # The children run in background threads; their completion is proven by
    # the notices below (a live thread count is inherently racy).
    import time as _time

    deadline = _time.monotonic() + 20
    while _time.monotonic() < deadline and len(box.get("notices") or []) < 2:
        _time.sleep(0.2)
    assert len(box.get("notices")) == 2
    assert all("Фоновая подзадача" in n or "готово" in n for n in box["notices"])
    assert "альфа" in box["notices"][0] or "альфа" in box["notices"][1]


# ------------------------------------------------------ output_schema

SCHEMA = {"type": "object", "required": ["sum"], "properties": {"sum": {"type": "integer"}}}


def _schema_loop(tmp_path, monkeypatch, parent_script, child_script, child_repeat_last=False):
    """A loop whose delegate children are served by `child_script`."""
    import reeve.runtime as runtime
    from reeve.runtime import build_loop

    parent_provider = FakeProvider(parent_script)
    child_provider = FakeProvider(child_script, repeat_last=child_repeat_last)
    providers = iter([parent_provider, child_provider])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    return loop, parent_provider, child_provider


def test_contract_passes_when_the_child_answers_by_the_schema(tmp_path, monkeypatch):
    loop, _, child_provider = _schema_loop(
        tmp_path, monkeypatch,
        [
            assistant_tool("delegate_task", {"task": "посчитай 5+3", "output_schema": SCHEMA}),
            assistant_text("готово"),
        ],
        [assistant_text('{"sum": 8}')],
    )
    result = loop.run("делегируй")
    assert result.completed is True
    tool_messages = [m.content for m in loop._transcript if m.role == "tool"]
    assert '{"sum": 8}' in tool_messages[0]
    # The contract block rides in the CHILD's context (its task text), not
    # in the parent-facing report.
    assert "КОНТРАКТ ВЫВОДА" in (child_provider.calls[0][-1].content or "")


def test_a_bad_json_answer_gets_exactly_one_correction_turn(tmp_path, monkeypatch):
    loop, _, child_provider = _schema_loop(
        tmp_path, monkeypatch,
        [
            assistant_tool("delegate_task", {"tasks": [{"task": "посчитай 5+3", "output_schema": SCHEMA}]}),
            assistant_text("готово"),
        ],
        [
            assistant_text("Сумма равна восьми!"),  # prose: fails the contract
            assistant_text('{"sum": 8}'),  # the correction turn: correct JSON
        ],
    )
    result = loop.run("делегируй")
    assert result.completed is True
    tool_messages = [m.content for m in loop._transcript if m.role == "tool"]
    assert "не соответствует контракту" not in tool_messages[0]  # corrected in place
    assert '"sum": 8' in tool_messages[0]
    # The child consumed exactly two turns: original + one correction, and
    # the correction turn carried the validation errors verbatim.
    assert len(child_provider.calls) == 2
    retry_text = child_provider.calls[1][-1].content or ""
    # Prose fails at the JSON parse stage — that is the error the child sees.
    assert "не прошёл контракт вывода" in retry_text and "не является корректным JSON" in retry_text


def test_a_still_wrong_answer_fails_honestly_with_the_errors(tmp_path, monkeypatch):
    loop, _, _ = _schema_loop(
        tmp_path, monkeypatch,
        [
            assistant_tool("delegate_task", {"tasks": [{"task": "посчитай 5+3", "output_schema": SCHEMA}]}),
            assistant_text("готово"),
        ],
        [assistant_text("никак не осилю")],
        child_repeat_last=True,
    )
    result = loop.run("делегируй")
    assert result.completed is True
    tool_messages = [m.content for m in loop._transcript if m.role == "tool"]
    assert "не соответствует контракту вывода после одного исправления" in tool_messages[0]
    assert "ожидался тип object" in tool_messages[0] or "итог не является" in tool_messages[0]


def test_a_broken_schema_is_refused_before_any_spend(tmp_path, monkeypatch):
    loop, parent_provider, _ = _schema_loop(
        tmp_path, monkeypatch,
        [
            assistant_tool("delegate_task", {
                "tasks": [{"task": "посчитай 5+3", "output_schema": "это не схема"}],
            }),
            assistant_text("готово"),
        ],
        [assistant_text("ребёнок не нужен")],
    )
    result = loop.run("делегируй")
    assert result.completed is True
    tool_messages = [m.content for m in loop._transcript if m.role == "tool"]
    assert "output_schema должен быть JSON-объектом" in tool_messages[0]
    # The parent still makes its own final call; the child provider never served.
    assert result.api_calls == 2
    assert len(parent_provider.calls) == 2


# ------------------------------------------------------ continue a child

def test_continue_session_runs_the_child_on_its_own_transcript(tmp_path, monkeypatch):
    """delegate_task(continue_session, message): the finished child resumes
    on its OWN transcript — the continue request carries the restored history
    (it remembers what it did) and answers about it."""
    parent_provider = FakeProvider([
        assistant_tool("delegate_task", {"tasks": [{"task": "запомни код: пиксель-42"}]}),
        assistant_text("готово"),
    ])
    child_original = FakeProvider([assistant_text("запомнил код пиксель-42")])
    child_continue = FakeProvider([assistant_text("код был пиксель-42")])
    providers = iter([parent_provider, child_original, child_continue])

    import reeve.runtime as runtime
    from reeve.runtime import build_loop

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: next(providers))
    loop = build_loop(make_settings(tmp_path), Mode.ONESHOT, workdir=tmp_path, platform="chat")
    result = loop.run("делегируй запоминание")
    assert result.completed is True
    tool_messages = [m.content for m in loop._transcript if m.role == "tool"]
    assert "сессия подзадачи:" in tool_messages[0]
    import re as _re

    sid = _re.search(r"сессия подзадачи: (\w+)", tool_messages[0]).group(1)
    del _re
    # The child session exists in storage with the remembered content.
    from reeve.storage import Storage

    storage = Storage(tmp_path / "state" / "reeve.sqlite3")
    full_id = storage.find_session_by_prefix(sid)
    assert full_id and "пиксель-42" in " ".join(
        m.content or "" for m in storage.get_messages(full_id)
    )

    # Continue: the parent passes the prefix; the child resumes its own
    # transcript — the continue request carries the restored history.
    registry = loop._registry
    tool = registry.get("delegate_task")
    answer = tool.run({"continue_session": sid, "message": "Какой код я тебе давал? Одним словом."}, tmp_path)
    assert "Продолжение ребёнка" in answer
    assert "пиксель-42" in answer
    continue_request = child_continue.calls[0]
    restored_text = " ".join(m.content or "" for m in continue_request)
    assert "пиксель-42" in restored_text  # the original turn is in the history
    assert "Какой код я тебе давал" in restored_text  # and the new question rides last
