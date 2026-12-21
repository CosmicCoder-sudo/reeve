"""execute_code kernel: persistence, guarded RPC, limits, env scrub."""

from __future__ import annotations

import json

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.kernel import ToolKernel  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402
from reeve.storage import Storage  # noqa: E402


def test_kernel_persists_state_between_cells(tmp_path):
    calls: list[tuple[str, dict]] = []

    def tool_call(name, args):
        calls.append((name, args))
        if name == "read_file":
            return (tmp_path / args["path"]).read_text(encoding="utf-8")
        return "ок"

    kernel = ToolKernel(tool_call=tool_call, allowed_tools=["read_file"], workdir=tmp_path, timeout_seconds=20)
    first = kernel.run_cell("x = 21 * 2")
    assert first["status"] == "ok" and first["kernel_reused"] is False
    second = kernel.run_cell("print(x)")
    assert second["status"] == "ok" and second["output"].strip() == "42"
    assert second["kernel_reused"] is True
    kernel.close()


def test_kernel_rpc_tool_calls_pass_through_callback(tmp_path):
    (tmp_path / "note.txt").write_text("содержимое заметки", encoding="utf-8")
    calls: list[str] = []

    def tool_call(name, args):
        calls.append(name)
        return (tmp_path / args["path"]).read_text(encoding="utf-8")

    kernel = ToolKernel(tool_call=tool_call, allowed_tools=["read_file"], workdir=tmp_path, timeout_seconds=20)
    cell = kernel.run_cell('print(reeve_tools.read_file(path="note.txt"))')
    assert cell["status"] == "ok"
    assert "содержимое заметки" in cell["output"]
    assert cell["tool_calls_made"] == 1
    assert calls == ["read_file"]
    kernel.close()


def test_kernel_unknown_tool_and_rpc_error_are_data(tmp_path):
    kernel = ToolKernel(tool_call=lambda name, args: (_ for _ in ()).throw(RuntimeError("нет сети")), allowed_tools=["web_search"], workdir=tmp_path, timeout_seconds=20)
    cell = kernel.run_cell('reeve_tools.web_search(query="x")')
    assert cell["status"] == "error"
    assert "нет сети" in cell["error"]
    kernel.close()


def test_kernel_cell_timeout_kills_and_reports(tmp_path):
    kernel = ToolKernel(tool_call=lambda name, args: "ок", allowed_tools=[], workdir=tmp_path, timeout_seconds=1)
    cell = kernel.run_cell("import time; time.sleep(10)")
    assert cell["status"] == "error"
    assert "не уложилась" in cell["error"]
    kernel.close()  # second close is safe


def test_kernel_caps_stdout(tmp_path):
    kernel = ToolKernel(tool_call=lambda name, args: "ок", allowed_tools=[], workdir=tmp_path, timeout_seconds=20)
    cell = kernel.run_cell("print('X' * 100000)")
    assert len(cell["output"]) < 60000
    assert "обрезан" in cell["output"]
    kernel.close()


def test_kernel_scrubs_secret_env(tmp_path):
    monkey_env = {"REEVE_API_KEY": "secret", "SOME_TOKEN": "t", "HOME": "/home/x", "PATH": "/usr/bin"}
    import os

    real_env = os.environ.copy()
    os.environ.clear()
    os.environ.update(monkey_env)
    try:
        kernel = ToolKernel(tool_call=lambda name, args: "ок", allowed_tools=[], workdir=tmp_path, timeout_seconds=20)
        cell = kernel.run_cell(
            "import os; print('REEVE_API_KEY' in os.environ, 'SOME_TOKEN' in os.environ, 'PATH' in os.environ)"
        )
        kernel.close()
    finally:
        os.environ.clear()
        os.environ.update(real_env)
    assert cell["output"].strip() == "False False True"


def test_kernel_max_tool_calls_per_cell(tmp_path):
    count = {"n": 0}

    def tool_call(name, args):
        count["n"] += 1
        return "ок"

    kernel = ToolKernel(tool_call=tool_call, allowed_tools=["read_file"], workdir=tmp_path, timeout_seconds=20, max_tool_calls=3)
    cell = kernel.run_cell(
        "for i in range(6):\n"
        "    try:\n"
        "        reeve_tools.read_file(path='x')\n"
        "    except Exception as exc:\n"
        "        print('err', i)\n"
    )
    assert cell["status"] == "ok"
    assert count["n"] == 3  # the budget stopped the calls; the script kept running
    kernel.close()


def test_execute_code_registered_only_when_enabled(tmp_path, monkeypatch):
    settings = Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    assert loop._registry.get("execute_code") is None
    settings.config.tools.code_execution = True
    loop_on = build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    assert loop_on._registry.get("execute_code") is not None


def test_execute_code_requires_confirmation_every_call(tmp_path, monkeypatch):
    """Unattended → refused; interactive → the owner is asked each time."""
    settings = Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")
    settings.config.tools.code_execution = True
    monkeypatch.setattr(
        runtime,
        "make_provider",
        lambda s, model=None: FakeProvider([
            assistant_tool("execute_code", {"code": "print(1)"}),
            assistant_text("не получилось"),
        ]),
    )
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    result = loop.run("посчитай в питоне")
    assert result.completed is True
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert "ЗАПРЕЩЕНО" in tool_messages[0].content

    asked: list[str] = []
    approvals: list[bool] = [True, False]

    def confirm(question: str) -> bool:
        asked.append(question)
        return approvals.pop(0)

    provider2 = FakeProvider([
        assistant_tool("execute_code", {"code": "print(2+2)"}),
        assistant_tool("execute_code", {"code": "print(3+3)"}),
        assistant_text("готово"),
    ])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider2)
    loop2 = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=confirm)
    result2 = loop2.run("посчитай дважды")
    assert result2.completed is True
    assert len(asked) == 2  # every execute_code call asked
    assert "Python" in asked[0] or "execute_code" in asked[0]


def test_execute_code_end_to_end_through_guard(tmp_path, monkeypatch):
    """Interactive approval → the script's tool calls go through the guard too."""
    settings = Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")
    settings.config.tools.code_execution = True
    (tmp_path / "note.txt").write_text("данные из файла", encoding="utf-8")
    provider = FakeProvider([
        assistant_tool("execute_code", {"code": "print(reeve_tools.read_file(path='note.txt'))"}),
        assistant_text("прочитал в коде"),
    ])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=lambda q: True)
    result = loop.run("прочитай файл в питоне")
    assert result.completed is True
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert "данные из файла" in tool_messages[0].content
    # The inner tool call landed in the audit trail with its own marker.
    events = loop._storage.get_tool_events(result.session_id)
    assert any("execute_code" in ev.tool_name and "note.txt" in json.dumps(ev.arguments) for ev in events)
