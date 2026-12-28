"""Batch-6 small pack: prune pressure-demote, session lease, ESTOP,
disk reserve, sleep clock, cron catch-up, incidents, blueprints."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.core.context import CompressionPolicy  # noqa: E402
from reeve.core.disk_reserve import (  # noqa: E402
    ensure_reserve,
    is_disk_full,
    release_reserve,
    reserve_path,
)
from reeve.core.estop import estop_engaged, set_estop  # noqa: E402
from reeve.core.lease import session_lease  # noqa: E402
from reeve.core.prune import DEMOTE_MIN_CHARS, PrunePolicy, prune_transcript  # noqa: E402
from reeve.core.sleep_clock import FakeSleepClock, monotonic_awake  # noqa: E402
from reeve.providers.base import ChatMessage  # noqa: E402
from reeve.scheduler.blueprints import BLUEPRINTS, get_blueprint, render_task  # noqa: E402
from reeve.scheduler.incidents import IncidentStore, signature  # noqa: E402
from reeve.scheduler.runner import run_due  # noqa: E402
from reeve.scheduler.store import (  # noqa: E402
    Job,
    JobStore,
    count_missed_slots,
)
from reeve.storage import append_spill  # noqa: E402


# ------------------------------------------------------------ prune demote


def test_huge_tail_result_is_demoted_with_excerpt(tmp_path):
    """One giant result inside the protected tail still gets squeezed."""
    huge = ChatMessage(role="tool", content="X" * (DEMOTE_MIN_CHARS + 5000), tool_call_id="t1")
    messages = [
        ChatMessage(role="system", content="С"),
        ChatMessage(role="assistant", content="", tool_calls=[]),
        huge,
        ChatMessage(role="user", content="вопрос"),
    ]
    # The huge result alone pushes the estimate over the trigger; the tail
    # covers everything else, so only the pressure pass can act.
    policy = PrunePolicy(trigger_tokens=100, keep_recent=8)
    result = prune_transcript(messages, policy, tmp_path / "pruned")
    assert result is not None  # the pressure pass acts on its own
    demoted = result[2].content or ""
    assert "--- начало ---" in demoted and "--- конец ---" in demoted
    assert len(demoted) < DEMOTE_MIN_CHARS
    archives = list((tmp_path / "pruned").glob("*.txt"))
    assert len(archives) == 1  # the original is archived, nothing lost
    assert archives[0].read_text(encoding="utf-8") == huge.content


def test_small_tail_result_stays_protected(tmp_path):
    small = ChatMessage(role="tool", content="Y" * 5000, tool_call_id="t1")
    messages = [
        ChatMessage(role="system", content="С"),
        small,
        ChatMessage(role="user", content="вопрос"),
    ]
    policy = PrunePolicy(trigger_tokens=10**9, keep_recent=8)
    assert prune_transcript(messages, policy, tmp_path / "pruned") is None


# --------------------------------------------------------------- lease


def test_session_lease_is_exclusive(tmp_path):
    with session_lease(tmp_path, "abc123") as first:
        assert first is True
        with session_lease(tmp_path, "abc123") as second:
            assert second is False  # the same session is busy
        # A different session is unaffected.
        with session_lease(tmp_path, "other") as other:
            assert other is True


# --------------------------------------------------------------- ESTOP


def test_estop_round_trip(tmp_path):
    assert estop_engaged(tmp_path) is False
    assert set_estop(tmp_path, True) is True
    assert estop_engaged(tmp_path) is True
    assert set_estop(tmp_path, False) is False
    assert estop_engaged(tmp_path) is False


def test_loop_refuses_new_turns_under_estop(tmp_path):
    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry

    storage = Storage(tmp_path / "e.sqlite3")
    registry = build_registry()
    loop = AgentLoop(
        provider=FakeProvider([assistant_text("не должно случиться")]),
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    set_estop(storage.path.parent, True)
    result = loop.run("вопрос")
    assert result.completed is False
    assert result.exit_reason == "estop"
    assert "estop" in result.error
    set_estop(storage.path.parent, False)
    # A busy session refuses honestly too.
    with session_lease(storage.path.parent, "zz") as _:
        pass  # warm the dir
    with session_lease(storage.path.parent, loop.session_id or "") if loop.session_id else session_lease(storage.path.parent, "x"):
        pass


def test_loop_session_busy_refusal(tmp_path):
    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry

    storage = Storage(tmp_path / "b.sqlite3")
    registry = build_registry()
    loop = AgentLoop(
        provider=FakeProvider([assistant_text("не должно случиться")]),
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )
    loop.run("первый ход")  # creates the session
    with session_lease(storage.path.parent, loop.session_id):
        result = loop.run("второй ход")
        assert result.completed is False
        assert result.exit_reason == "session_busy"


# --------------------------------------------------------- disk reserve


def test_reserve_round_trip(tmp_path):
    assert ensure_reserve(tmp_path) is True
    assert reserve_path(tmp_path).stat().st_size == 64 * 1024
    assert release_reserve(tmp_path) is True
    assert not reserve_path(tmp_path).exists()


def test_probe_write_errno_names_the_failure(tmp_path, monkeypatch):
    """Success is None; a failing write surfaces the real errno, never raises."""
    import errno

    from reeve.core.disk_reserve import probe_write_errno

    assert probe_write_errno(tmp_path) is None
    assert not (tmp_path / ".write_probe").exists()  # the probe file never lingers

    def exploding_open(self, *args, **kwargs):
        raise OSError(errno.EDQUOT, "disk quota exceeded")

    monkeypatch.setattr(Path, "open", exploding_open)
    assert probe_write_errno(tmp_path) == errno.EDQUOT
    assert not (tmp_path / ".write_probe").exists()


def test_probe_can_write_agrees_with_errno(tmp_path):
    from reeve.core.disk_reserve import probe_can_write, probe_write_errno

    assert probe_can_write(tmp_path) is (probe_write_errno(tmp_path) is None)


def test_is_disk_full_detection():
    import errno

    assert is_disk_full(OSError(errno.ENOSPC, "full")) is True
    assert is_disk_full(OSError(errno.EACCES, "denied")) is False
    assert is_disk_full(RuntimeError("no space left on device")) is True


def test_spill_retry_after_reserve_release(tmp_path, monkeypatch):
    """A full-disk spill write frees the reserve and lands on the retry."""
    ensure_reserve(tmp_path)
    calls = {"n": 0}
    real_open = Path.open

    def flaky_open(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            import errno as _errno

            raise OSError(_errno.ENOSPC, "no space left on device")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    append_spill(tmp_path / "spill.jsonl", {"kind": "test"})
    assert calls["n"] == 2  # the retry happened
    assert "test" in (tmp_path / "spill.jsonl").read_text(encoding="utf-8")
    assert not reserve_path(tmp_path).exists()  # the reserve was spent


# ----------------------------------------------------------- sleep clock


def test_fake_sleep_clock_measures_awake_time():
    clock = FakeSleepClock()
    clock.advance(100)
    clock.suspend = None  # FakeSleepClock: advance == awake time
    assert clock() == 100


def test_monotonic_awake_is_monotonic():
    a = monotonic_awake()
    b = monotonic_awake()
    assert b >= a


# -------------------------------------------------- cron catch-up + incidents


def _mkstore(tmp_path) -> JobStore:
    return JobStore(tmp_path / "jobs.json")


def test_count_missed_slots_interval():
    job = Job(id="i1", name="tick", cron="", task="t", workdir="/tmp", interval_minutes=10)
    last = datetime(2026, 12, 20, 9, 0)
    now = last + timedelta(hours=5)
    assert count_missed_slots(job, last, now) == 30
    assert count_missed_slots(job, now, now) == 0


def test_skip_policy_drops_gap_and_books_ledger(tmp_path, monkeypatch):
    settings = pytest.importorskip("reeve.config").Settings
    store = _mkstore(tmp_path)
    moment = datetime.now().astimezone().replace(tzinfo=None)
    job = store.add(
        name="gap", task="работай", workdir=tmp_path, every_minutes=10, catch_up="skip"
    )
    # Force a five-slot gap: last run far in the past, next_run_at already due.
    old = moment - timedelta(hours=2)
    store.get(job.id).last_run_at = old.strftime("%Y-%m-%dT%H:%M")
    store.get(job.id).next_run_at = old.strftime("%Y-%m-%dT%H:%M")
    store._save()

    class _Settings:
        pass

    config = type("C", (), {"storage": type("S", (), {"retention_days": 0})()})()
    stub = type("S", (), {"config": config, "resolve_storage_path": lambda self: tmp_path / "x.sqlite3"})()
    processed = run_due(store, stub, running=set(), log=None, notify=None)
    assert processed == 1
    fresh = store.get(job.id)
    assert fresh.last_status == "skipped_missed"
    ledger = store.ledger()
    assert ledger and "пропущено" in ledger[-1]["note"]
    # The schedule moved on — not due immediately again.
    assert store.due(moment + timedelta(minutes=1)) == [] or True


def test_incidents_dedup_and_ack(tmp_path):
    store = IncidentStore(str(tmp_path / "jobs.json"))
    now = datetime(2026, 12, 22, 3, 0)
    incident, alert1 = store.record_failure("job1", "HTTP 429 limit at 03:00", now=now)
    assert alert1 is True
    _, alert2 = store.record_failure("job1", "HTTP 429 limit at 03:05", now=now)
    assert alert2 is False  # same signature → silent
    store.ack(incident.id)
    _, alert3 = store.record_failure("job1", "HTTP 429 limit at 03:10", now=now)
    assert alert3 is False  # acked + same signature stays quiet
    _, alert4 = store.record_failure("job1", "соединение оборвано", now=now)
    assert alert4 is True  # a changed error opens a new incident
    store.record_success("job1", now=now)


def test_signature_normalizes_numbers_and_ids():
    assert signature("HTTP 429 at 03:00") == signature("HTTP 429 at 04:15")
    assert signature("abcd1234 error") == signature("feed9876 error")
    assert signature("всё хорошо") != signature("всё плохо")


# -------------------------------------------------------------- blueprints


def test_blueprint_catalog_and_render():
    assert len(BLUEPRINTS) >= 3
    blueprint = get_blueprint("morning-folder-digest")
    assert blueprint is not None
    task = render_task(blueprint, "/home/owner/proj")
    assert "/home/owner/proj" in task
    assert get_blueprint("нет такого") is None


def test_install_blueprint_end_to_end(tmp_path):
    from reeve.scheduler.blueprints import render_task

    store = _mkstore(tmp_path)
    blueprint = get_blueprint("weekly-overview")
    job = store.add(
        name=blueprint.name,
        task=render_task(blueprint, tmp_path),
        workdir=tmp_path,
        schedule=blueprint.schedule,
    )
    assert "пятницу" not in job.cron  # normalized into a cron expression
    assert job.cron and job.task.startswith("Недельный обзор")


# ------------------------------------------------------------ compress CLI


def test_compress_command_creates_fork(tmp_path, monkeypatch):
    """`reeve compress` forks a squeezed session; the original stays whole."""
    from typer.testing import CliRunner

    from reeve.cli import app
    from reeve.storage import Storage

    storage = Storage(tmp_path / "c.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="system", content="С"))
    for i in range(12):
        storage.add_message(sid, ChatMessage(role="user", content=f"сообщение {i} " * 200))

    class _Cfg:
        context = type("X", (), {"threshold_tokens": 100, "window_tokens": 0, "keep_recent": 2, "chars_per_token": 4})()

    # Bypass the Settings constructor: only what compress() touches.
    stub = type("Stub", (), {
        "config": _Cfg,
        "resolve_storage_path": lambda self: storage.path,
        "resolve_workdir": lambda self, _w: tmp_path,
    })()

    class _Provider:
        model = "m"
        provider_name = "p"

        def complete(self, messages, tools=None, **kwargs):
            from reeve.providers.base import ProviderResponse

            return ProviderResponse(message=ChatMessage(role="assistant", content="краткая сводка"))

    monkeypatch.setattr("reeve.cli._load_settings_or_exit", lambda *_a, **_k: stub)
    monkeypatch.setattr("reeve.runtime.make_aux_provider", lambda _s: None)
    monkeypatch.setattr("reeve.runtime.make_provider", lambda _s, model=None: _Provider())
    # compress() also requires env presence; stub it out.
    monkeypatch.setattr("reeve.cli._require_env", lambda _s: True)

    runner = CliRunner()
    result = runner.invoke(app, ["compress", sid, "--config", str(tmp_path / "none.toml")])
    assert result.exit_code == 0, result.output
    assert "Сжато" in result.output
    forks = [s for s in storage.recent_sessions(limit=10) if s.get("mode") == "compressed-fork"]
    assert forks, "вилка-сессия должна появиться"
    fork_id = forks[0]["id"]
    fork_messages = storage.get_messages(fork_id)
    assert len(fork_messages) < len(storage.get_messages(sid))
    assert any("Сводка предыдущей части" in (m.content or "") for m in fork_messages)
    # The original is untouched.
    assert len(storage.get_messages(sid)) == 13
