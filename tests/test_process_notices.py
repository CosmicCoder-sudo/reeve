"""Background-process completion notices: watch patterns, poll breaker,
loop injection and the proactive Telegram follow-up."""

from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.tools.processes import (  # noqa: E402
    collect_notices,
    format_notices,
    NOTICE_MARKER,
    build_process_tools,
)


@pytest.fixture()
def tools(tmp_path):
    box: dict = {"procs": {}}
    start, poll, kill = build_process_tools(tmp_path / "logs", box)
    return start, poll, kill, box


def _finish(entry_process) -> None:
    """Wait out a short process (bounded, no sleeps longer than 2s)."""
    deadline = time.monotonic() + 2.0
    while entry_process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)


# ------------------------------------------------------------ start options


def test_start_rejects_bad_regex(tools, tmp_path):
    start, _, _, _ = tools
    result = start.run(
        {"command": "true", "watch_patterns": ["([bad"]},
        tmp_path,
    )
    assert result.startswith("Ошибка: некорректный регэксп")


def test_watch_pattern_hit_queues_notice(tools, tmp_path):
    start, poll, _, box = tools
    result = start.run(
        {
            "command": "echo 'BUILD FAILED'",
            "notify_on_complete": True,
            "watch_patterns": ["BUILD FAILED"],
        },
        tmp_path,
    )
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    deadline = time.monotonic() + 2.0
    log = box["procs"][handle]["log"]
    while time.monotonic() < deadline and "BUILD FAILED" not in log.read_text(encoding="utf-8", errors="replace"):
        time.sleep(0.02)
    poll.run({"handle": handle}, tmp_path)  # scan happens on poll
    notices = collect_notices(box)
    assert notices and notices[0]["kind"] == "pattern"
    assert "BUILD FAILED" in notices[0]["excerpt"]
    assert "FAILED" in format_notices(notices)
    # One notice per pattern: a second poll adds nothing.
    poll.run({"handle": handle}, tmp_path)
    assert collect_notices(box) == []


# ------------------------------------------------------------ poll breaker


def test_poll_breaker_after_two_unchanged_polls(tools, tmp_path):
    start, poll, _, _ = tools
    result = start.run({"command": "sleep 30", "notify_on_complete": True}, tmp_path)
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    poll.run({"handle": handle}, tmp_path)  # baseline
    poll.run({"handle": handle}, tmp_path)  # unchanged result #1
    third = poll.run({"handle": handle}, tmp_path)  # unchanged result #2
    assert "Хватите опрашивать" in third


def test_breaker_not_for_plain_processes(tools, tmp_path):
    start, poll, _, _ = tools
    result = start.run({"command": "sleep 30"}, tmp_path)
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    poll.run({"handle": handle}, tmp_path)
    assert "Хватите опрашивать" not in poll.run({"handle": handle}, tmp_path)


# --------------------------------------------------------- exit notices


def test_exit_notice_delivered_once_and_entry_cleaned(tools, tmp_path):
    start, poll, _, box = tools
    result = start.run({"command": "true", "notify_on_complete": True}, tmp_path)
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    entry = box["procs"][handle]
    _finish(entry["proc"])
    notices = collect_notices(box)
    assert len(notices) == 1 and notices[0]["kind"] == "exit" and notices[0]["code"] == 0
    assert handle not in box["procs"]  # delivered — no zombie record
    assert collect_notices(box) == []


def test_non_notify_exit_leaves_no_notice(tools, tmp_path):
    start, _, _, box = tools
    result = start.run({"command": "true"}, tmp_path)
    handle = re.search(r"Процесс (\w+) запущен", result).group(1)
    _finish(box["procs"][handle]["proc"])
    assert collect_notices(box) == []


def test_format_notices_exit_wording(tools):
    text = format_notices([{"handle": "ab12", "command": "make build", "kind": "exit", "code": 0}])
    assert text.startswith(NOTICE_MARKER)
    assert "успешно" in text


# -------------------------------------------------------------- loop drain


def _make_loop(tmp_path, provider, process_box):
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry

    registry = build_registry()
    return AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=Storage(tmp_path / "pn.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        process_box=process_box,
    )


def test_loop_injects_completion_notice_mid_turn(tmp_path):
    """A queued exit notice reaches the transcript at the iteration boundary."""
    box: dict = {"procs": {}}
    # Pre-queue a notice as if a process finished between turns.
    box["procs"]["ff01"] = {
        "proc": type("P", (), {"poll": lambda self: 0, "returncode": 0})(),
        "log": tmp_path / "x.log", "command": "make build", "started": "ff01",
        "notify": True, "patterns": [], "matched": set(),
        "scan_offset": 0, "unchanged": 0, "notices": [],
    }
    first = FakeProvider([assistant_tool("todo_read", {}), assistant_text("готово, сборка прошла")])
    loop = _make_loop(tmp_path, first, box)
    result = loop.run("что там со сборкой?")
    assert result.completed is True
    assert "ff01" not in box["procs"]  # drained and cleaned
    # The second provider call saw the notice as a system message.
    second_call = first.calls[-1]
    assert any(
        m.role == "system" and NOTICE_MARKER in (m.content or "") and "успешно" in m.content
        for m in second_call
    )


# ------------------------------------------------------- telegram follow-up


def test_telegram_followup_turn_after_exit(tmp_path, monkeypatch):
    """The gateway runs a proactive follow-up turn and sends its answer."""
    from reeve.gateways.telegram import TelegramGateway

    box: dict = {"procs": {}}
    box["procs"]["ee01"] = {
        "proc": type("P", (), {"poll": lambda self: 0, "returncode": 0})(),
        "log": tmp_path / "x.log", "command": "pytest", "started": "ee01",
        "notify": True, "patterns": [], "matched": set(),
        "scan_offset": 0, "unchanged": 0, "notices": [],
    }

    gateway = TelegramGateway.__new__(TelegramGateway)  # bypass heavy __init__
    sent: list[tuple[int, str]] = []
    turns: list[str] = []

    class _Loop:
        _process_box = box
        session_id = "s1"

        def run(self, text, **kwargs):
            turns.append(text)

            class R:
                final_text = f"ответ на: {text.splitlines()[0][:20]}"
                exit_reason = "final_text"

            return R()

    gateway._loop = _Loop()
    gateway._loop_built = True
    gateway._drafts = {}  # streaming drafts: __init__ was bypassed above
    gateway._voice_reply_next = False  # voice replies: same bypass
    gateway._send = lambda chat_id, text: sent.append((chat_id, text))
    gateway._client = type("C", (), {
        "send_chat_action": lambda self, chat_id: None,
        "send_message": lambda self, chat_id, text: sent.append((chat_id, text)),
    })()
    gateway._log = lambda *_: None
    # Final answers go through the delivery ledger; give it a real store.
    from reeve.gateways.delivery import DeliveryLedger
    from reeve.gateways.flood import FloodWindow, SendPacer

    gateway._ledger = DeliveryLedger(tmp_path / "deliveries.json")
    gateway._deliveries_done = threading.Event()
    gateway._deliveries_done.set()
    gateway._flood = FloodWindow(tmp_path / "flood.json")
    gateway._pacer = SendPacer(interval=0.01)
    gateway._process_turn(42, "запусти тесты")
    assert len(turns) == 2
    assert turns[1].startswith("[Фоновый процесс]")
    assert sent[-1] == (42, "ответ на: [Фоновый процесс]")
    assert "ee01" not in box["procs"]
    # The follow-up does not recurse.
    gateway._process_turn(42, "ещё раз", followup=True)
    assert len(turns) == 3
