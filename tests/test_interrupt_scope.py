"""InterruptScope: a parent stop reaches delegate children; never the reverse."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Settings  # noqa: E402
from reeve.core.loop import EXIT_INTERRUPTED, InterruptScope  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path) -> Settings:
    from reeve.config import Config

    return Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def test_scope_latch_interrupts_late_child(tmp_path):
    """A cancel LATCHES: a child registering after it is interrupted at
    its first iteration — the cancel never loses the race."""
    scope = InterruptScope()
    scope.cancel("тестовая отмена")
    settings = make_settings(tmp_path)
    provider = FakeProvider([assistant_text("не должно выполниться")])
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    loop._provider = provider
    with scope.track(loop):
        result = loop.run("любая задача")
    assert result.exit_reason == EXIT_INTERRUPTED
    assert provider._index == 0  # the model call never happened
    assert scope._tracked == []  # registration undone on exit


def test_parent_interrupt_fans_out_to_tracked_child(tmp_path):
    """The parent loop's request_interrupt interrupts a child tracked in
    its scope mid-turn; the child consumes its own flag, the parent stops
    at its next boundary, and the next parent turn runs normally."""
    from reeve.config import Config

    settings = make_settings(tmp_path)
    parent = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])

    # The child's turn: iteration 1 (gated mid-call, so the interrupt
    # lands while the child is provably inside its turn) makes a tool
    # call; iteration 2 checks the flag and exits interrupted.
    call_started = threading.Event()
    release_call = threading.Event()

    class GatedProvider(FakeProvider):
        def complete(self, messages, tools=None, **kwargs):
            call_started.set()
            release_call.wait(5)
            return super().complete(messages, tools, **kwargs)

    child = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=["list_files"])
    child._provider = GatedProvider([
        assistant_tool("list_files", {"path": "."}),
        assistant_text("дитя выполнено"),
    ])

    def interrupter():
        call_started.wait(5)  # the child is inside its turn
        parent.request_interrupt()  # fans out through the scope
        release_call.set()

    worker = threading.Thread(target=lambda: child.run("работа ребёнка"), daemon=True)
    t = threading.Thread(target=interrupter, daemon=True)
    with parent.scope.track(child):
        t.start()
        worker.start()
        worker.join(15)
    t.join(5)
    assert child._turn_count == 1  # the turn ran (one interrupted turn)
    assert child._interrupt_requested is False  # consumed by the child turn
    assert parent._interrupt_requested is True  # the parent stops next
    assert parent.scope._tracked == []  # registration undone on exit
    # The pending parent stop lands on the parent's own next turn (it was
    # never in its own cycle — nobody consumed it yet), and the turn after
    # that runs normally: one stop, one consumed flag.
    parent._provider = FakeProvider([
        assistant_text("приём прерывания"),
        assistant_text("родитель продолжился"),
    ])
    pending = parent.run("первый ход после отмычки")
    assert pending.exit_reason == EXIT_INTERRUPTED
    after = parent.run("следующий ход")
    assert after.completed is True


def test_untracked_loop_not_touched_by_parent_cancel(tmp_path):
    from reeve.config import Config

    settings = make_settings(tmp_path)
    parent = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    stranger = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    parent.request_interrupt()
    assert stranger._interrupt_requested is False  # scope isolation
    assert parent.scope.reason is not None  # latched for real children


def test_delegate_children_die_with_parent(tmp_path, monkeypatch):
    """The real wiring: a delegate batch runs its children tracked in the
    parent's scope; a parent stop reaches them mid-run and the tool
    reports the stop honestly."""
    import reeve.tools.delegate as delegate_mod

    settings = make_settings(tmp_path)
    parent = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    scope_box = {"loop": parent}

    class _Child:
        def __init__(self) -> None:
            self._interrupt_requested = False

        def request_interrupt(self) -> None:
            self._interrupt_requested = True

        def run(self, task):
            started.set()
            release.wait(5)
            if self._interrupt_requested:
                class RInterrupted:
                    final_text = "Ход остановлен владельцем."
                    exit_reason = "interrupted"
                    usage = type("U", (), {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})()
                    api_calls = 1
                    session_id = "child1"

                return RInterrupted()

            class R:
                final_text = "готово"
                exit_reason = "final_text"
                usage = type("U", (), {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})()
                api_calls = 1
                session_id = "child1"

            return R()

        @property
        def _storage(self):
            return None

    started = threading.Event()
    release = threading.Event()
    built: list[_Child] = []

    def fake_build(settings_arg, mode, **kwargs):
        child = _Child()
        built.append(child)
        return child

    original = runtime.build_loop
    runtime.build_loop = fake_build
    try:
        tool = delegate_mod.build_delegate_task_tool(
            settings, child_enabled=[], record=lambda *a: None, scope_box=scope_box
        )

        def interrupter():
            started.wait(5)
            # Both children registered? The fan-out reaches whatever is
            # tracked; stagger so the first is mid-run when the stop lands.
            while len(parent.scope._tracked) < 2:
                if release.wait(0.05):
                    return
            parent.request_interrupt()
            release.set()

        threading.Thread(target=interrupter, daemon=True).start()
        out = tool.run(
            {"tasks": [
                {"task": "первая долгая подзадача"},
                {"task": "вторая долгая подзадача"},
            ]},
            tmp_path,
        )
    finally:
        runtime.build_loop = original
    assert len(built) == 2
    assert parent.scope._tracked == []  # all registrations undone
    assert "остановлена" in out  # the children report the stop honestly
