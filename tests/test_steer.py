"""Steer: mid-turn owner guidance delivered at the tool-tail boundary."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.core.loop import EXIT_INTERRUPTED  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path) -> Settings:
    from reeve.config import Config, Settings

    config = Config()
    config.server.require_cloud = False  # gateless by test convention
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def test_steer_lands_after_tool_result(tmp_path, monkeypatch):
    """Guidance queued while the tool batch runs lands as a marker user
    row right after the newest tool result — role alternation intact."""
    settings = make_settings(tmp_path)

    turn_started = __import__("threading").Event()
    release = __import__("threading").Event()

    class GatedProvider(FakeProvider):
        def complete(self, messages, tools=None, **kwargs):
            if self._index == 0:
                # The FIRST call waits: the owner steers while the model
                # call + tool batch are in flight; the delivery point is
                # the next iteration start (tail = tool result).
                turn_started.set()
                release.wait(5)
            return super().complete(messages, tools, **kwargs)

    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=["list_files"])
    loop._provider = GatedProvider([
        assistant_tool("list_files", {"path": "."}),
        assistant_text("всё учёл"),
    ])

    def steerer():
        turn_started.wait(5)
        assert loop.steer("  и ещё проверь тесты  ") is True
        release.set()

    t = __import__("threading").Thread(target=steerer, daemon=True)
    t.start()
    result = loop.run("проверь проект")
    t.join(5)
    assert result.completed is True
    roles = [m.role for m in loop._transcript]
    # assistant(tool_calls) → tool → user(steer) → assistant(final)
    assert "user" in roles[roles.index("tool") + 1: -1]
    steer_row = next(
        m for m in loop._transcript if m.role == "user" and "ВНЕПОЛОСНОЕ СООБЩЕНИЕ ВЛАДЕЛЬЦА" in (m.content or "")
    )
    assert "и ещё проверь тесты" in steer_row.content  # stripped, one-shot
    assert loop._drain_steer() == ""  # drained once


def test_multiple_steers_concatenate(tmp_path):
    settings = make_settings(tmp_path)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    loop.steer("первое")
    loop.steer("второе")
    assert loop._drain_steer() == "первое\nвторое"


def test_steer_queued_at_turn_end_carries_into_next_turn(tmp_path):
    """A steer arriving DURING compression/turn-exit (after the cycle)
    must not be lost: normal completion keeps it queued and the NEXT
    turn merges it into its opening user row."""
    settings = make_settings(tmp_path)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    loop._provider = FakeProvider([
        assistant_text("первый ход"),
        assistant_text("второй ход"),
    ])
    # The race shape: the steer arrives while the previous turn is
    # finishing (compression/exit) — it queues and must carry into the
    # NEXT turn's opening row.
    loop.run("первый ход")
    loop.steer("не забудь про тесты")
    loop.run("второй ход")
    second_call = loop._provider.calls[-1]
    last_user = [m for m in second_call if m.role == "user"][-1]
    assert "не забудь про тесты" in (last_user.content or "")
    assert "ВНЕПОЛОСНОЕ" in (last_user.content or "")
    assert loop._drain_steer() == ""


def test_empty_steer_refused(tmp_path):
    settings = make_settings(tmp_path)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    assert loop.steer("   ") is False


def test_interrupt_drops_unread_steer(tmp_path):
    settings = make_settings(tmp_path)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    loop.steer("уже не актуально")
    loop.request_interrupt()
    result = loop.run("что угодно")
    assert result.exit_reason == EXIT_INTERRUPTED
    assert loop._drain_steer() == ""  # the stop dropped unread guidance


def test_runner_steer_rejects_idle(tmp_path, monkeypatch):
    """An idle turn is rejected: the caller sends a normal message."""
    import threading

    from reeve.server import RpcDispatcher

    settings = make_settings(tmp_path)
    call_started = threading.Event()
    release = threading.Event()

    class GatedProvider(FakeProvider):
        def complete(self, messages, tools=None, **kwargs):
            call_started.set()
            release.wait(5)
            return super().complete(messages, tools, **kwargs)

    providers = iter([GatedProvider([assistant_text("финал")])])

    def make_provider(settings_arg, model=None):
        return next(providers)

    monkeypatch.setattr(runtime, "make_provider", make_provider)
    dispatcher = RpcDispatcher(settings)
    turn_id = dispatcher._turns.start("фоновая задача", None)
    call_started.wait(5)  # the turn is provably running now
    steered = dispatcher._turns.steer(turn_id, "глянь ещё тесты")
    assert steered == {"steered": True}
    release.set()
    # An unknown turn is rejected honestly at any moment.
    rejected = dispatcher._turns.steer("turn-99999", "текст")
    assert rejected == {"steered": False, "reason": "idle"}
