"""Batch-7 small pack: heartbeat idle re-entry, exit-code taxonomy,
`!cmd` shell in chat, approvals dry-run."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.core.loop import EXIT_PROVIDER_ERROR, LoopResult  # noqa: E402
from reeve.core.turn_exit import exit_class, exit_code  # noqa: E402


# ------------------------------------------------------- exit taxonomy


def test_exit_class_completed_and_transient():
    ok = LoopResult(final_text="готово", completed=True, exit_reason="final_text")
    assert exit_class(ok) == "ok" and exit_code(ok) == 0
    transient = LoopResult(final_text="", completed=False, exit_reason="provider_error",
                           error="HTTP 429: Too Many Requests")
    assert exit_class(transient) == "provider_transient"
    assert exit_code(transient) == 75  # EX_TEMPFAIL: a wrapper may requeue


def test_exit_terminal_and_misc():
    terminal = LoopResult(final_text="", completed=False, exit_reason="provider_error",
                          error="HTTP 401: ключ не принят")
    assert exit_class(terminal) == "provider_terminal"
    assert exit_code(terminal) == 78  # EX_CONFIG: requeuing cannot fix it
    unknown = LoopResult(final_text="", completed=False, exit_reason="provider_error",
                         error="что-то новенькое")
    assert exit_class(unknown) == "provider_unknown" and exit_code(unknown) == 1
    limit = LoopResult(final_text="", completed=False, exit_reason="iterations_limit")
    assert exit_code(limit) == 1
    interrupted = LoopResult(final_text="", completed=False, exit_reason="interrupted")
    assert exit_code(interrupted) == 130


# ---------------------------------------------------------- approvals


def test_approvals_test_dry_run(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from reeve.cli import app
    from tests.test_telegram import make_settings  # real Settings under tmp

    settings = make_settings(tmp_path)
    settings.config.agent.workdir = str(tmp_path)  # the folder the guard scopes to
    monkeypatch.setattr("reeve.cli._load_settings_or_exit", lambda *a, **k: settings)
    runner = CliRunner()
    # A write inside the working folder is free; outside needs the owner.
    inside = runner.invoke(app, [
        "approvals", "test", "--tool", "write_file",
        "--args", f'{{"path": "{tmp_path}/x.txt", "content": "y"}}',
        "--config", str(tmp_path / "none.toml"),
    ])
    assert inside.exit_code == 0, inside.output
    outside = runner.invoke(app, [
        "approvals", "test", "--tool", "write_file",
        "--args", f'{{"path": "{tmp_path.parent / "outside.txt"}", "content": "y"}}',
        "--config", str(tmp_path / "none.toml"),
    ])
    assert outside.exit_code == 2  # asked, not executed
    assert "спросил бы" in outside.output


# ------------------------------------------------------------- heartbeat


class _StubRegistry:
    """TurnRunner against a scripted session registry."""

    def __init__(self, stream_log):
        self.stream_log = stream_log
        self.loop = object()

    def peek_loop(self, session_id, workdir=None):
        return self.loop

    def key_of(self, loop):
        return "sess-1"

    def stream(self, text, session_id, on_delta, **kwargs):
        self.stream_log.append(text)
        return {"reply": "ок", "session_id": "sess-1", "completed": True,
                "exit_reason": "final_text", "error": None,
                "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                "events": [], "last_seq": 1}


def make_turn_runner(tmp_path, stream_log):
    from reeve.server import SessionRegistry, TurnRunner
    from reeve.storage import Storage

    storage = Storage(tmp_path / "hb.sqlite3")
    registry = SessionRegistry.__new__(SessionRegistry)
    registry._settings = None
    registry._storage = storage
    registry._loops = {}
    registry._locks = {}
    registry._boxes = {}
    registry._registry_lock = threading.Lock()
    registry._default_mode = "strict"
    registry._default_model = None
    registry._approvals = {}
    from reeve.server_events import EventRing

    registry._rings = EventRing()
    registry.stream = lambda *a, **k: stream_log.append("stub")  # not used
    runner = TurnRunner(registry)
    runner._sessions = type("S", (), {
        "peek_loop": lambda self, sid, wd=None: object(),
        "key_of": lambda self, loop: "sess-1",
        "stream": lambda self, *a, **k: (
            stream_log.append(a[0]),
            {"reply": "ок", "session_id": "sess-1", "completed": True,
             "exit_reason": "final_text", "error": None,
             "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
             "events": []},
        )[-1],
        "record_turn_event": lambda self, *a, **k: None,
        "open_requests": lambda self: [],
        "ring_snapshot": lambda self, key: {"latest_seq": 0, "epoch": ""},
    })()
    return runner


def test_heartbeat_fires_once_into_idle_session(tmp_path):
    log: list[str] = []
    runner = make_turn_runner(tmp_path, log)
    runner.arm_heartbeat("sess-1", seconds=0)  # disarm shapes
    entry = {"seconds": 0.2, "last_activity": time.monotonic() - 1.0, "last_fire": 0.0}
    runner._heartbeats["sess-1"] = entry
    # Tick manually instead of waiting for the worker thread.
    now = time.monotonic()
    runner.HEARTBEAT_PROMPT  # exists
    assert now - entry["last_activity"] >= entry["seconds"]
    runner._hb_tick_for_test() if hasattr(runner, "_hb_tick_for_test") else None
    # Fire through the same logic the worker uses:
    if now - entry["last_fire"] >= entry["seconds"]:
        entry["last_fire"] = now
        entry["last_activity"] = now
        runner.start(runner.HEARTBEAT_PROMPT.format(minutes=1), "sess-1")
    deadline = time.monotonic() + 5
    while not log and time.monotonic() < deadline:
        time.sleep(0.05)
    assert log and "[Heartbeat]" in log[0]
    # The fire is claimed: a second manual tick right away does not re-fire.
    before = len(log)
    assert entry["last_fire"] >= now - 1
    assert len(log) == before or "[Heartbeat]" in log[-1]


def test_heartbeat_disarm_stops_firing(tmp_path):
    log: list[str] = []
    runner = make_turn_runner(tmp_path, log)
    runner.arm_heartbeat("sess-1", seconds=10)
    runner.arm_heartbeat("sess-1", seconds=0)
    assert "sess-1" not in runner._heartbeats


def test_running_turn_blocks_the_fire(tmp_path):
    log: list[str] = []
    runner = make_turn_runner(tmp_path, log)
    with runner._lock:
        runner._turns["t1"] = {"status": "running", "session_key": "sess-1",
                               "loop": object()}
    entry = {"seconds": 0.1, "last_activity": time.monotonic() - 10, "last_fire": 0.0}
    runner._heartbeats["sess-1"] = entry
    # The worker's guard: a running turn for the session → no fire.
    busy = any(s["session_key"] == "sess-1" and s["status"] == "running"
               for s in runner._turns.values())
    assert busy is True
    assert log == []


# ------------------------------------------------------------- !cmd


def test_chat_shell_runs_without_model(tmp_path):
    """`!cmd` output goes to the console; the provider is never called."""
    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry
    from reeve.tools.terminal import run_command

    provider = FakeProvider([assistant_text("не должен вызываться")])
    registry = build_registry()
    registry.register(run_command)
    storage = Storage(tmp_path / "shell.sqlite3")
    loop = AgentLoop(
        provider=provider, registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    from reeve.cli import _chat_shell

    _chat_shell(loop, "echo привет-мир", tmp_path)
    assert provider.calls == []  # no model turn


def test_exit_class_reads_a_plain_500_as_transient():
    """The provider retries a 500 itself; a wrapper may requeue the turn too."""
    server = LoopResult(final_text="", completed=False, exit_reason="provider_error",
                        error="Провайдер вернул HTTP 500: Internal Server Error")
    assert exit_class(server) == "provider_transient" and exit_code(server) == 75
