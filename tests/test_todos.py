"""Session todo list: validation, rendering, tools, compression re-injection."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.context import CompressionPolicy, SUMMARY_MARKER  # noqa: E402
from reeve.core.loop import AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.core.todos import TODO_MARKER, TodoList, build_todo_tools  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


# --------------------------------------------------------------- TodoList

def test_replace_validates_and_bumps_revision():
    todos = TodoList()
    assert todos.revision == 0
    rev = todos.replace([{"text": "шаг один", "status": "done"}, {"text": "шаг два"}])
    assert rev == 1
    assert todos.items == [
        {"text": "шаг один", "status": "done"},
        {"text": "шаг два", "status": "pending"},
    ]
    assert todos.replace([{"text": "шаг три", "status": "in_progress"}]) == 2


def test_replace_rejects_bad_input():
    todos = TodoList()
    with pytest.raises(ValueError):
        todos.replace("не список")
    with pytest.raises(ValueError):
        todos.replace([{"text": "", "status": "pending"}])
    with pytest.raises(ValueError):
        todos.replace([{"text": "x", "status": "later"}])
    with pytest.raises(ValueError):
        todos.replace([{"text": "a"}, "строка"])
    with pytest.raises(ValueError):
        todos.replace([{"text": "т" * 501}])


def test_max_items_cap():
    todos = TodoList()
    with pytest.raises(ValueError):
        todos.replace([{"text": f"п{i}"} for i in range(51)])


def test_render_and_message():
    todos = TodoList()
    assert "пусто" in todos.render()
    todos.replace([{"text": "первый шаг", "status": "in_progress"}])
    rendered = todos.render()
    assert TODO_MARKER in rendered
    assert "→" in rendered and "первый шаг" in rendered
    message = todos.as_message()
    assert message.role == "system"
    assert TODO_MARKER in message.content


# ------------------------------------------------------------------ tools

def test_todo_tools_roundtrip():
    todos = TodoList()
    read_tool, write_tool = build_todo_tools(todos)
    assert "пусто" in read_tool.run({}, Path("/tmp"))
    written = write_tool.run({"items": [{"text": "шаг", "status": "pending"}]}, Path("/tmp"))
    assert "ревизия 1" in written
    assert "шаг" in read_tool.run({}, Path("/tmp"))
    # Both tools are free for the guard.
    assert read_tool.approval({}, Path("/tmp")) is None
    assert write_tool.approval({}, Path("/tmp")) is None


def test_todo_write_error_becomes_text():
    todos = TodoList()
    _, write_tool = build_todo_tools(todos)
    # Through the registry: a bad status becomes an error text, not an exception.
    from reeve.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register(write_tool)
    result = registry.execute("todo_write", {"items": [{"text": "x", "status": "нет"}]}, Path("/tmp"))
    assert result.startswith("Ошибка")


# --------------------------------------------------- loop re-injection

def _make_loop(tmp_path, provider, todos, policy):
    registry = build_registry()
    todo_read_tool, todo_write_tool = build_todo_tools(todos)
    registry.register(todo_read_tool)
    registry.register(todo_write_tool)
    storage = Storage(tmp_path / "todo.sqlite3")
    return AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        context_policy=policy,
        todo_list=todos,
    )


def test_plan_survives_compression(tmp_path):
    # threshold=1 → compression fires after every turn (model + summarizer).
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=1)
    provider = FakeProvider(
        [
            # Turn 1: the plan is written, then the turn ends, then squeezing.
            assistant_tool("todo_write", {"items": [{"text": "составить план", "status": "in_progress"}]}),
            assistant_text("план записан"),
            assistant_text("СЖАТО."),
            # Turn 2: plan rides after the summary.
            assistant_text("продолжаю"),
            assistant_text("СЖАТО два."),
            # Turn 3: the plan is still there after another squeeze.
            assistant_text("заканчиваю"),
            assistant_text("СЖАТО три."),
        ]
    )
    todos = TodoList()
    loop = _make_loop(tmp_path, provider, todos, policy)
    loop.run("начни работу")
    assert todos.revision == 1

    loop.run("продолжай")  # compression runs after this turn → marker injected
    todo_messages = [
        m for m in loop._transcript if m.role == "system" and TODO_MARKER in (m.content or "")
    ]
    assert todo_messages, "план задач должен быть ре-инъецирован после компрессии"
    assert "составить план" in todo_messages[-1].content

    loop.run("ещё ход")
    todo_messages = [
        m for m in loop._transcript if m.role == "system" and TODO_MARKER in (m.content or "")
    ]
    assert "составить план" in todo_messages[-1].content


def test_empty_plan_is_not_injected(tmp_path):
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=1)
    provider = FakeProvider([assistant_text("ответ"), assistant_text("СЖАТО.")])
    loop = _make_loop(tmp_path, provider, TodoList(), policy)
    loop.run("просто спросим")
    todo_messages = [
        m for m in loop._transcript if m.role == "system" and TODO_MARKER in (m.content or "")
    ]
    assert not todo_messages


def test_summary_marker_still_present_alongside_plan(tmp_path):
    policy = CompressionPolicy(threshold_tokens=1, keep_recent=1)
    provider = FakeProvider(
        [
            assistant_tool("todo_write", {"items": [{"text": "шаг А"}]}),
            assistant_text("готово"),
            assistant_text("СЖАТО."),
            assistant_text("ход два завершён"),
            assistant_text("СЖАТО два."),
        ]
    )
    loop = _make_loop(tmp_path, provider, TodoList(), policy)
    loop.run("ход 1")
    loop.run("ход 2")
    contents = [m.content or "" for m in loop._transcript]
    assert any(SUMMARY_MARKER in c for c in contents)
    assert any(TODO_MARKER in c for c in contents)
