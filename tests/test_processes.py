"""Background processes: guarded start, output polling, kill."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.approval import ApprovalNeed, Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.tools.processes import build_process_tools  # noqa: E402


@pytest.fixture()
def tools(tmp_path):
    box: dict = {}
    return build_process_tools(tmp_path / "processes", box) + (box,)


def make_settings(tmp_path) -> Settings:
    return Settings(config=Config(), config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")


def test_start_requires_confirmation(tmp_path, tools):
    start, poll, kill = tools[:3]
    need = start.approval({"command": "sleep 30"}, tmp_path)
    assert isinstance(need, ApprovalNeed)
    assert "sleep 30" in need.description
    # poll/kill of own handles are free
    assert poll.approval({"handle": "x"}, tmp_path) is None
    assert kill.approval({"handle": "x"}, tmp_path) is None


def test_start_poll_and_kill(tmp_path, tools):
    start, poll, kill, box = tools
    tmp_path.mkdir(parents=True, exist_ok=True)
    result = start.run({"command": "echo фоновый вывод; sleep 30"}, tmp_path)
    assert "запущен" in result
    handle = result.split()[1]
    # Output lands in the log file.
    for _ in range(20):
        polled = poll.run({"handle": handle}, tmp_path)
        if "фоновый вывод" in polled:
            break
        time.sleep(0.2)
    assert "фоновый вывод" in polled
    assert "работает" in polled
    # Kill stops it; the entry stays pollable for the final state.
    assert "остановлен" in kill.run({"handle": handle}, tmp_path)
    final = poll.run({"handle": handle}, tmp_path)
    assert "завершён" in final


def test_start_empty_command_and_unknown_handle(tmp_path, tools):
    start, poll, kill = tools[:3]
    assert "пустая команда" in start.run({"command": ""}, tmp_path)
    assert "не найден" in poll.run({"handle": "нету"}, tmp_path)
    assert "не найден" in kill.run({"handle": "нету"}, tmp_path)


def test_start_executes_in_workdir(tmp_path, tools):
    start, poll, kill = tools[:3]
    (tmp_path / "файл.txt").write_text("рядом", encoding="utf-8")
    result = start.run({"command": "cat файл.txt"}, tmp_path)
    handle = result.split()[1]
    for _ in range(20):
        polled = poll.run({"handle": handle}, tmp_path)
        if "рядом" in polled:
            break
        time.sleep(0.2)
    assert "рядом" in polled
    kill.run({"handle": handle}, tmp_path)
