"""Tests for the scheduler: cron parser, JSON job store, runner and CLI."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from reeve.scheduler.cron import matches, next_run, parse_cron
from reeve.scheduler.runner import run_due, run_job
from reeve.scheduler.store import (
    JobError,
    JobStore,
    job_is_script,
    job_kind,
    next_moment,
    parse_schedule_phrase,
    schedule_label,
)
from reeve.scheduler.tool import build_schedule_tool

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

runner_cli = CliRunner()


def make_settings(tmp_path):
    from reeve.config import Config, Settings

    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )
    return settings


@pytest.fixture
def runtime_env(tmp_path, monkeypatch):
    """Storage under tmp (XDG), clean REEVE_* vars."""
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path


def add_past_due_job(store, tmp_path, name="утро"):
    store.add(name=name, cron="* * * * *", task="сделай сводку", workdir=tmp_path)
    job = store.get(name)
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    return store.get(name)


def dt(*args):
    return datetime(*args)


# ---------------------------------------------------------------- parser

def test_parse_cron_all_field_kinds():
    expr = parse_cron("*/15,45 9-11 1,15 * 1-5")
    assert expr.minutes == {0, 15, 30, 45}
    assert expr.hours == {9, 10, 11}
    assert expr.dom == {1, 15}
    assert expr.months == set(range(1, 13))
    assert not expr.dom_star and not expr.dow_star


def test_parse_cron_sunday_zero_and_seven_equal():
    assert parse_cron("0 9 * * 0").dow == parse_cron("0 9 * * 7").dow == {6}


def test_parse_cron_errors():
    for bad in ("* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
                "* * 32 * *", "* * * 13 *", "* * * * 8", "*/0 * * * *", "abc * * * *",
                "1-5 * * * 2-1"):
        with pytest.raises(ValueError):
            parse_cron(bad)


# ---------------------------------------------------------------- matches

def test_matches_basic_and_vixie_day_logic():
    sunday = dt(2026, 3, 15, 9, 30)   # Sunday
    monday = dt(2026, 3, 16, 9, 30)
    tuesday = dt(2026, 3, 17, 9, 30)
    assert matches(parse_cron("30 9 * * 0"), sunday)
    assert matches(parse_cron("30 9 * * 7"), sunday)   # 7 == Sunday
    assert not matches(parse_cron("30 9 * * 1"), sunday)
    assert matches(parse_cron("30 9 * * 1"), monday)
    # Both dom and dow restricted → either matches (vixie cron).
    either = parse_cron("30 9 15 * 1")
    assert matches(either, sunday)      # dom: 15th
    assert matches(either, monday)      # dow: Monday
    assert not matches(either, tuesday)
    assert not matches(parse_cron("31 9 * * *"), sunday)  # wrong minute
    assert not matches(parse_cron("30 10 * * *"), sunday)  # wrong hour


# ---------------------------------------------------------------- next_run

def test_next_run_same_day_and_next_day():
    expr = parse_cron("5 7 * * *")
    assert next_run(expr, dt(2026, 6, 1, 6, 0)) == dt(2026, 6, 1, 7, 5)
    assert next_run(expr, dt(2026, 6, 1, 7, 5)) == dt(2026, 6, 2, 7, 5)  # strictly after


def test_next_run_month_boundary():
    assert next_run(parse_cron("0 0 1 * *"), dt(2026, 1, 15, 12, 0)) == dt(2026, 2, 1, 0, 0)
    # December → January of the next year.
    assert next_run(parse_cron("0 0 1 * *"), dt(2026, 12, 15, 12, 0)) == dt(2027, 1, 1, 0, 0)


def test_next_run_skips_non_matching_days():
    # Mondays only: from Sunday evening → Monday 09:00.
    assert next_run(parse_cron("0 9 * * 1"), dt(2026, 6, 7, 22, 0)) == dt(2026, 6, 8, 9, 0)


def test_next_run_none_within_horizon():
    # Only Feb 30th — that day does not exist.
    assert next_run(parse_cron("0 0 30 2 *"), dt(2026, 1, 1)) is None


# ---------------------------------------------------------------- store

def test_store_add_and_get_roundtrip(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add(name="утро", cron="5 7 * * *", task="сводка", workdir=tmp_path)
    assert store.get("утро") is not None
    job = store.get("утро")
    assert job.cron == "5 7 * * *"
    assert job.next_run_at != ""
    # Reload from disk — persistence works.
    reloaded = JobStore(tmp_path / "jobs.json")
    assert reloaded.get("утро").task == "сводка"


def test_store_rejects_duplicates_bad_cron_empty_fields(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add(name="a", cron="* * * * *", task="x", workdir=tmp_path)
    with pytest.raises(JobError, match="уже существует"):
        store.add(name="a", cron="* * * * *", task="y", workdir=tmp_path)
    with pytest.raises(JobError, match="cron"):
        store.add(name="b", cron="плохой", task="x", workdir=tmp_path)
    with pytest.raises(JobError, match="--task"):
        store.add(name="c", cron="* * * * *", task="  ", workdir=tmp_path)


def test_store_enable_disable_remove(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add(name="a", cron="* * * * *", task="x", workdir=tmp_path)
    assert store.set_enabled("a", False).enabled is False
    assert store.due(dt(2099, 1, 1)) == []  # disabled is never due
    assert store.set_enabled("a", True).enabled is True
    assert store.due(dt(2099, 1, 1)) != []
    removed = store.remove("a")
    assert store.get("a") is None and removed.name == "a"
    with pytest.raises(JobError, match="не найдено"):
        store.remove("a")


def test_store_due_and_mark_result(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add(name="a", cron="* * * * *", task="x", workdir=tmp_path)
    job = store.get("a")
    assert store.due(dt(2099, 1, 1)) and store.get("a") in store.due(dt(2099, 1, 1))
    store.mark_result(
        job.id, status="error", error="нет сети", session_id="s1",
        next_run_at=dt(2030, 1, 1, 5, 0),
    )
    reloaded = JobStore(tmp_path / "jobs.json")
    fresh = reloaded.get("a")
    assert fresh.last_status == "error"
    assert fresh.last_error == "нет сети"
    assert fresh.last_session_id == "s1"
    assert fresh.next_run_at == "2030-01-01T05:00"


def test_store_broken_file_refused(tmp_path):
    path = tmp_path / "jobs.json"
    path.write_text("{битый json", encoding="utf-8")
    with pytest.raises(JobError, match="повреждён"):
        JobStore(path)


def test_store_atomic_write_leaves_no_tmp(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add(name="a", cron="* * * * *", task="x", workdir=tmp_path)
    assert not (tmp_path / "jobs.tmp").exists()
    assert (tmp_path / "jobs.json").is_file()


# ---------------------------------------------------------------- runner

@pytest.mark.integration
def test_run_due_executes_job_and_advances_schedule(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("сводка готова")]))
    store = JobStore(runtime_env / "jobs.json")
    job = add_past_due_job(store, runtime_env)
    settings = make_settings(runtime_env)
    processed = run_due(store, settings, running=set())
    assert processed == 1
    fresh = store.get("утро")
    assert fresh.last_status == "ok"
    assert fresh.last_session_id
    assert fresh.next_run_at > "2000-01-01"  # schedule moved forward


@pytest.mark.integration
def test_run_due_provider_error_is_recorded(runtime_env, monkeypatch):
    import reeve.runtime as runtime
    from reeve.providers.base import ProviderError

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([ProviderError("нет сети")]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    processed = run_due(store, make_settings(runtime_env), running=set())
    assert processed == 1
    fresh = store.get("утро")
    assert fresh.last_status == "error"
    assert "нет сети" in fresh.last_error
    assert fresh.next_run_at > "2000-01-01"  # retried on schedule despite the error


@pytest.mark.integration
def test_run_due_skips_disabled(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    store.set_enabled("утро", False)
    assert run_due(store, make_settings(runtime_env), running=set()) == 0


@pytest.mark.integration
def test_run_due_notifies_with_result(runtime_env, monkeypatch):
    """The notify hook (used by gateways) receives every job with a result."""
    import reeve.runtime as runtime

    monkeypatch.setattr(
        runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("сводка готова")])
    )
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    seen: list[tuple[str, bool, str]] = []
    processed = run_due(
        store,
        make_settings(runtime_env),
        running=set(),
        notify=lambda job, result: seen.append((job.name, result.completed, result.final_text)),
    )
    assert processed == 1
    assert seen == [("утро", True, "сводка готова")]


@pytest.mark.integration
def test_run_due_skipped_while_another_process_holds_lock(runtime_env, monkeypatch):
    """The cross-process jobs lock: a second daemon skips its whole tick."""
    import fcntl
    import os

    import reeve.runtime as runtime

    # An empty script makes any actual job run fail loudly — a clean proof
    # that the locked tick really skipped everything.
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    notes: list[tuple[object, str, str]] = []

    lock_fd = os.open(store.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR)
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        processed = run_due(
            store,
            make_settings(runtime_env),
            running=set(),
            log=lambda job, status, brief: notes.append((job, status, brief)),
        )
        assert processed == 0
        assert notes and notes[0][0] is None
        assert "другой процесс" in notes[0][2]
    finally:
        os.close(lock_fd)  # releases the flock

    processed = run_due(store, make_settings(runtime_env), running=set())
    assert processed == 1


@pytest.mark.integration
def test_run_due_marks_skipped_when_already_running(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    processed = run_due(store, make_settings(runtime_env), running={store.get("утро").id})
    assert processed == 1
    assert store.get("утро").last_status == "skipped_running"


@pytest.mark.integration
def test_scheduled_run_denies_outside_write(runtime_env, monkeypatch):
    """Приёмка стража в безлюдном режиме: запись вне workdir запрещена."""
    import reeve.runtime as runtime
    from reeve.storage import Storage

    outside = runtime_env.parent / "планировщик-вне.txt"
    monkeypatch.setattr(
        runtime,
        "make_provider",
        lambda s, model=None: FakeProvider(
            [
                assistant_tool("write_file", {"path": str(outside), "content": "x"}),
                assistant_text("Не могу: запрещено."),
            ]
        ),
    )
    store = JobStore(runtime_env / "jobs.json")
    job = add_past_due_job(store, runtime_env)
    result = run_job(job, make_settings(runtime_env))
    assert result.completed is True
    assert not outside.exists()
    db = runtime_env / "state" / "reeve" / "reeve.sqlite3"
    events = Storage(db).get_tool_events(result.session_id)
    assert events and events[0].status == "denied"


# ---------------------------------------------------------------- CLI

@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """cwd + config.toml (storage и scheduler в tmp) + .env; REEVE_* чистые."""
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_API_KEY", "REEVE_BASE_URL", "REEVE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.toml").write_text(
        '[provider]\nname = "test"\n'
        f'[storage]\npath = "{tmp_path / "reeve.sqlite3"}"\n'
        f'[scheduler]\npath = "{tmp_path / "jobs.json"}"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "REEVE_API_KEY=k\nREEVE_BASE_URL=https://api.test/v1\nREEVE_MODEL=fake-model\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.e2e
def test_jobs_add_list_disable_rm_roundtrip(cli_env):
    from reeve.cli import app

    result = runner_cli.invoke(
        app,
        ["jobs", "add", "--name", "утро", "--cron", "5 7 * * *", "--task", "сводка", "--workdir", str(cli_env)],
    )
    assert result.exit_code == 0, result.output
    assert "Создано задание" in result.output
    assert "07:05" in result.output

    result = runner_cli.invoke(app, ["jobs", "list"])
    assert result.exit_code == 0 and "утро" in result.output and "5 7 * * *" in result.output

    result = runner_cli.invoke(app, ["jobs", "disable", "утро"])
    assert result.exit_code == 0 and "выключено" in result.output

    result = runner_cli.invoke(app, ["jobs", "enable", "утро"])
    assert result.exit_code == 0 and "включено" in result.output and "Следующий запуск" in result.output

    result = runner_cli.invoke(app, ["jobs", "rm", "утро"])
    assert result.exit_code == 0 and "Удалено" in result.output
    result = runner_cli.invoke(app, ["jobs", "list"])
    assert "Заданий нет" in result.output


@pytest.mark.e2e
def test_jobs_add_invalid_cron_fails(cli_env):
    from reeve.cli import app

    result = runner_cli.invoke(app, ["jobs", "add", "--name", "x", "--cron", "кривой", "--task", "т"])
    assert result.exit_code == 2
    assert "cron" in result.output.lower() or "Некорректный" in result.output


@pytest.mark.e2e
def test_jobs_add_duplicate_name_fails(cli_env):
    from reeve.cli import app

    args = ["jobs", "add", "--name", "утро", "--cron", "* * * * *", "--task", "т", "--workdir", str(cli_env)]
    assert runner_cli.invoke(app, args).exit_code == 0
    result = runner_cli.invoke(app, args)
    assert result.exit_code == 2 and "уже существует" in result.output


@pytest.mark.e2e
def test_jobs_add_interval_and_one_shot_forms(cli_env):
    from reeve.cli import app
    from reeve.scheduler.store import JobStore, job_kind

    ok = runner_cli.invoke(
        app,
        ["jobs", "add", "--name", "тик", "--every-minutes", "20", "--task", "сводка", "--workdir", str(cli_env)],
    )
    assert ok.exit_code == 0, ok.output
    assert "каждые 20 мин" in ok.output

    future = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    ok = runner_cli.invoke(
        app,
        ["jobs", "add", "--name", "напоминание", "--at", future, "--task", "взносы", "--workdir", str(cli_env)],
    )
    assert ok.exit_code == 0, ok.output
    assert "однократно" in ok.output

    store = JobStore(cli_env / "jobs.json")
    assert job_kind(store.get("тик")) == "interval"
    assert job_kind(store.get("напоминание")) == "once"

    two_forms = runner_cli.invoke(
        app,
        ["jobs", "add", "--name", "дубль", "--cron", "* * * * *", "--every-minutes", "5", "--task", "т", "--workdir", str(cli_env)],
    )
    assert two_forms.exit_code == 2 and "ровно одну форму" in two_forms.output

    listing = runner_cli.invoke(app, ["jobs", "list"])
    assert listing.exit_code == 0
    # Full schedule labels are asserted above and in the store unit tests;
    # here only that both rows render (the test terminal truncates columns).
    assert "тик" in listing.output and "напоминание" in listing.output


@pytest.mark.e2e
def test_schedule_once_runs_due_job(cli_env, monkeypatch):
    import reeve.runtime as runtime
    from reeve.cli import app
    from reeve.scheduler.store import JobStore

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("утренняя сводка")]))
    store = JobStore(cli_env / "jobs.json")
    add_past_due_job(store, cli_env)

    result = runner_cli.invoke(app, ["schedule", "--once"])
    assert result.exit_code == 0, result.output
    assert "утро" in result.output and "ok" in result.output
    fresh = JobStore(cli_env / "jobs.json").get("утро")
    assert fresh.last_status == "ok"
    assert fresh.next_run_at > "2000-01-01"


@pytest.mark.e2e
def test_jobs_run_manual(cli_env, monkeypatch):
    import reeve.runtime as runtime
    from reeve.cli import app

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("готово вручную")]))
    store = JobStore(cli_env / "jobs.json")
    add_past_due_job(store, cli_env)
    result = runner_cli.invoke(app, ["jobs", "run", "утро"])
    assert result.exit_code == 0, result.output
    assert "готово вручную" in result.output
    # Manual run must not move the schedule forward.
    assert store.get("утро").next_run_at == "2000-01-01T00:00"


@pytest.mark.e2e
def test_jobs_store_json_shape(cli_env):
    from reeve.cli import app

    runner_cli.invoke(app, ["jobs", "add", "--name", "a", "--cron", "* * * * *", "--task", "т", "--workdir", str(cli_env)])
    data = json.loads((cli_env / "jobs.json").read_text(encoding="utf-8"))
    assert data["jobs"][0]["name"] == "a"
    assert data["jobs"][0]["last_status"] == ""


def test_run_due_disables_job_with_corrupted_cron(runtime_env):
    """A corrupted cron must not re-fire every tick: the job gets disabled."""
    store = JobStore(runtime_env / "jobs.json")
    store.add(name="сломано", cron="* * * * *", task="т", workdir=runtime_env)
    job = store.get("сломано")
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    # Corrupt the cron directly in the store file (simulating manual edits).
    data = json.loads((runtime_env / "jobs.json").read_text(encoding="utf-8"))
    data["jobs"][0]["cron"] = "только одно поле"
    (runtime_env / "jobs.json").write_text(json.dumps(data), encoding="utf-8")

    store = JobStore(runtime_env / "jobs.json")
    processed = run_due(store, make_settings(runtime_env), running=set())
    assert processed == 1
    fresh = store.get("сломано")
    assert fresh.enabled is False
    assert fresh.last_status == "error"
    assert "битое расписание" in fresh.last_error


# ---------------------------------------------------- interval & one-shot

_TIME_FORMAT = "%Y-%m-%dT%H:%M"


def test_store_add_interval_job(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="каждые полчаса", every_minutes=30, task="сводка", workdir=tmp_path)
    assert job_kind(job) == "interval"
    assert job.cron == "" and job.interval_minutes == 30
    assert schedule_label(job) == "каждые 30 мин"
    first = datetime.strptime(job.next_run_at, _TIME_FORMAT)
    assert timedelta(minutes=29) < first - datetime.now() <= timedelta(minutes=31)


def test_store_add_once_job(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    future = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    job = store.add(name="напоминание", run_at=future, task="заплатить взносы", workdir=tmp_path)
    assert job_kind(job) == "once"
    # Stored normalized to the T-spelling of the store format.
    assert job.run_at == future.replace(" ", "T")
    assert schedule_label(job).startswith("однократно")


def test_store_add_rejects_zero_or_two_forms(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(JobError, match="ровно одну форму"):
        store.add(name="a", task="т", workdir=tmp_path)
    with pytest.raises(JobError, match="ровно одну форму"):
        store.add(name="a", cron="* * * * *", every_minutes=10, task="т", workdir=tmp_path)


def test_store_add_rejects_past_one_shot(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    past = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    with pytest.raises(JobError, match="в прошлом"):
        store.add(name="a", run_at=past, task="т", workdir=tmp_path)


def test_next_moment_interval_restarts_from_after(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="a", every_minutes=30, task="т", workdir=tmp_path)
    after = datetime(2026, 5, 1, 12, 0)
    assert next_moment(job, after) == datetime(2026, 5, 1, 12, 30)


def test_next_moment_once_keeps_fixed_moment(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(
        name="a", run_at="2027-01-05T09:30", task="т", workdir=tmp_path
    )
    assert next_moment(job, datetime(2026, 5, 1)) == datetime(2027, 1, 5, 9, 30)


def test_next_moment_corrupted_once_raises(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="a", cron="* * * * *", task="т", workdir=tmp_path)
    job.run_at = "мусор"
    with pytest.raises(JobError):
        next_moment(job, datetime.now())


def test_reschedule_interval_counts_from_now(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="a", every_minutes=60, task="т", workdir=tmp_path)
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    fresh = store.reschedule(job.id)
    moment = datetime.strptime(fresh.next_run_at, _TIME_FORMAT)
    assert timedelta(minutes=55) < moment - datetime.now() <= timedelta(minutes=61)


def test_reschedule_once_keeps_moment(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="a", run_at="2027-01-05T09:30", task="т", workdir=tmp_path)
    fresh = store.reschedule(job.id)
    assert fresh.run_at == "2027-01-05T09:30"
    assert fresh.next_run_at == "2027-01-05T09:30"


@pytest.mark.integration
def test_run_due_fires_one_shot_once_then_disables(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("готово")]))
    store = JobStore(runtime_env / "jobs.json")
    job = store.add(name="разок", run_at="2099-01-01T10:00", task="т", workdir=runtime_env)
    # Make it due without touching run_at (the catch-up path).
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    processed = run_due(store, make_settings(runtime_env), running=set())
    assert processed == 1
    fresh = store.get("разок")
    assert fresh.last_status == "ok"
    assert fresh.enabled is False  # fired once — left the rotation
    assert store.due(datetime.now()) == []


@pytest.mark.integration
def test_run_due_interval_job_advances_by_interval(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("сводка")]))
    store = JobStore(runtime_env / "jobs.json")
    job = store.add(name="тик", every_minutes=20, task="т", workdir=runtime_env)
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    before = datetime.now()
    assert run_due(store, make_settings(runtime_env), running=set()) == 1
    fresh = store.get("тик")
    assert fresh.enabled is True  # recurring — stays in the rotation
    moment = datetime.strptime(fresh.next_run_at, _TIME_FORMAT)
    assert timedelta(minutes=19) < moment - before <= timedelta(minutes=21)


# --------------------------------------------------------- schedule_job tool

def test_schedule_tool_creates_interval_job(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    tool = build_schedule_tool(store)
    text = tool.run(
        {"name": "сводка каждые полчаса", "task": "сделай сводку", "every_minutes": 30},
        tmp_path,
    )
    assert store.get("сводка каждые полчаса") is None  # предложение, не задание
    assert "Предложение" in text and "jobs approve" in text
    rows = store.proposals()
    assert len(rows) == 1 and rows[0]["every_minutes"] == 30
    job = store.approve_proposal(rows[0]["id"])
    assert job_kind(job) == "interval"


def test_schedule_tool_creates_one_shot_job(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    tool = build_schedule_tool(store)
    future = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    text = tool.run({"name": "напоминание", "task": "т", "run_at": future}, tmp_path)
    assert "Предложение" in text
    assert store.proposals() and store.proposals()[0]["run_at"] == future
    assert store.get("напоминание") is None  # не задание до подтверждения


def test_schedule_tool_errors_are_text(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    tool = build_schedule_tool(store)
    tool.run({"name": "a", "task": "т", "cron": "* * * * *"}, tmp_path)
    duplicate = tool.run({"name": "a", "task": "т", "cron": "* * * * *"}, tmp_path)
    assert duplicate.startswith("Ошибка") and "уже существует" in duplicate
    no_form = tool.run({"name": "b", "task": "т"}, tmp_path)
    assert "Ровно одна форма" in no_form
    past = tool.run({"name": "c", "task": "т", "run_at": "2020-01-01 09:00"}, tmp_path)
    assert "в прошлом" in past
    assert store.get("b") is None and store.get("c") is None


def test_schedule_tool_is_free_in_every_mode(tmp_path):
    tool = build_schedule_tool(JobStore(tmp_path / "jobs.json"))
    assert tool.approval({"name": "a", "task": "т", "cron": "* * * * *"}, tmp_path) is None


# ------------------------------------------------------ schedule phrases

@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("ежедневно в 9:00", {"cron": "0 9 * * *"}),
        ("every day at 9am", {"cron": "0 9 * * *"}),
        ("daily at 9pm", {"cron": "0 21 * * *"}),
        ("every monday 9am", {"cron": "0 9 * * 1"}),
        ("каждый вторник в 7:30", {"cron": "30 7 * * 2"}),
        ("по будням в 9am", {"cron": "0 9 * * 1-5"}),
        ("weekdays at 10", {"cron": "0 10 * * 1-5"}),
        ("weekends at 10", {"cron": "0 10 * * 6,0"}),
        ("воскресенье в 12:00", {"cron": "0 12 * * 0"}),
    ],
)
def test_parse_schedule_phrase_weekday_and_daily(phrase, expected):
    assert parse_schedule_phrase(phrase) == expected


def test_parse_schedule_phrase_interval_and_oneshot():
    assert parse_schedule_phrase("каждые 30 мин") == {"every_minutes": 30}
    assert parse_schedule_phrase("every 2h") == {"every_minutes": 120}
    assert parse_schedule_phrase("каждые 2 часа") == {"every_minutes": 120}
    parsed = parse_schedule_phrase("через 90 мин")
    assert set(parsed) == {"run_at"}  # a moment about now+90m


def test_parse_schedule_phrase_passes_cron_and_moment_through():
    assert parse_schedule_phrase("0 9 * * 1-5") == {"cron": "0 9 * * 1-5"}
    assert parse_schedule_phrase("2026-12-25 09:30") == {"run_at": "2026-12-25T09:30"}


def test_parse_schedule_phrase_unknown_unit_is_job_error():
    with pytest.raises(JobError):
        parse_schedule_phrase("каждые полчаса")


def test_store_add_accepts_schedule_phrase(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="утро", task="бриф", workdir=tmp_path, schedule="ежедневно в 9:00")
    assert job.cron == "0 9 * * *"
    assert schedule_label(job) == "cron: 0 9 * * *"


def test_store_add_schedule_conflicts_with_explicit_form(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(JobError, match="не всё сразу"):
        store.add(name="x", task="y", workdir=tmp_path, schedule="ежедневно в 9:00", cron="0 9 * * *")


# ---------------------------------------------------------- script jobs

def test_script_job_requires_owner_permission(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(JobError, match="только владелец"):
        store.add(name="sh", script="echo hi", workdir=tmp_path, schedule="каждые 5 мин")


def test_script_and_task_are_mutually_exclusive(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(JobError, match="ровно одно содержание"):
        store.add(name="x", task="промпт", script="echo", workdir=tmp_path, schedule="каждые 5 мин", allow_script=True)


def test_script_job_roundtrip_and_label(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="бэкап", script="tar -czf backup.tgz .", workdir=tmp_path, schedule="ежедневно в 3:00", allow_script=True)
    assert job_is_script(job)
    assert "скрипт" in schedule_label(job)
    assert job.cron == "0 3 * * *"
    fresh = JobStore(tmp_path / "jobs.json")  # survives a reload
    assert job_is_script(fresh.get("бэкап"))


def test_run_script_job_executes_without_model(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="эхо", script="echo готово", workdir=tmp_path, schedule="каждые 60 мин", allow_script=True)
    result = run_job(job, make_settings(tmp_path))
    assert result.completed is True
    assert result.exit_reason == "script"
    assert "готово" in result.final_text
    assert result.api_calls == 0


def test_run_script_job_reports_failure_honestly(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="падение", script="exit 3", workdir=tmp_path, schedule="каждые 60 мин", allow_script=True)
    result = run_job(job, make_settings(tmp_path))
    assert result.completed is False
    assert result.exit_reason == "script_error"
    assert "3" in (result.error or "")


def test_schedule_tool_refuses_script_creation(tmp_path):
    from reeve.scheduler.store import JobStore as Store

    tool = build_schedule_tool(Store(tmp_path / "jobs.json"))
    result = tool.run({"name": "x", "task": "y", "script": "rm -rf /"}, tmp_path)
    assert "только владелец" in result


# --------------------------------------------------- per-job model & context

def test_store_keeps_model_and_context_fields(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    job = store.add(name="бриф", task="сводка", workdir=tmp_path, schedule="ежедневно в 9:00",
                    model="deepseek-flash", context_from="abc12345")
    assert job.model == "deepseek-flash" and job.context_from == "abc12345"
    assert "модель: deepseek-flash" in schedule_label(job)
    fresh = JobStore(tmp_path / "jobs.json")  # survives a reload
    loaded = fresh.get("бриф")
    assert loaded.model == "deepseek-flash" and loaded.context_from == "abc12345"


def test_run_job_pins_model_and_forks_context(runtime_env, monkeypatch):
    """context_from forks the source session; the run continues from it."""
    import reeve.runtime as runtime
    from reeve.storage import Storage

    captured = {}

    def fake_make(settings, model=None):
        captured["model"] = model
        return FakeProvider([assistant_text("продолжаю сводку")])

    monkeypatch.setattr(runtime, "make_provider", fake_make)
    settings = make_settings(Path(runtime_env.name) if hasattr(runtime_env, "name") else Path("."))
    storage = Storage(settings.resolve_storage_path())
    source = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    from reeve.providers.base import ChatMessage

    storage.add_message(source, ChatMessage(role="system", content="ты — Рив"))  # sessions start with the prompt
    storage.add_message(source, ChatMessage(role="user", content="завёл проект: экспорт в Казахстан"))
    storage.add_message(source, ChatMessage(role="assistant", content="принято, веду учёт"))
    source_messages = storage.last_seq(source)
    storage.close()

    store = JobStore(Path(runtime_env.name) / "jobs.json" if Path(runtime_env.name).exists() else None)
    job = store.add(name="бриф", task="дневной бриф", workdir=runtime_env.name,
                    schedule="ежедневно в 9:00", context_from=source)
    result = run_job(job, make_settings(runtime_env.name))
    assert result.completed is True
    assert result.session_id != source  # a fork, not the original
    assert captured["model"] is None  # no pin → config default path


def test_run_job_unknown_context_session_is_an_error(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    store = JobStore(None)
    job = store.add(name="бриф2", task="сводка", workdir=runtime_env.name,
                    schedule="ежедневно в 9:00", context_from="нет-такой-сессии")
    result = run_job(job, make_settings(runtime_env.name))
    assert result.completed is False


# ------------------------------------------------------------- housekeeping

def test_maybe_housekeeping_runs_once_per_interval(runtime_env, monkeypatch):
    from reeve.scheduler.runner import HOUSEKEEPING_INTERVAL_SECONDS, maybe_housekeeping
    from reeve.config import Config, Settings
    from reeve.storage import Storage

    settings = make_settings(runtime_env.name)
    settings.config.storage.retention_days = 30
    storage = Storage(settings.resolve_storage_path())
    old = storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    storage._conn.execute(
        "UPDATE sessions SET created_at = ? WHERE id = ?",
        (("2020-01-01T00:00:00+00:00"), old),
    )
    storage._conn.commit()
    storage.close()

    state: dict = {}
    first = maybe_housekeeping(settings, state)
    assert first is not None and first["sessions"] == 1
    # Within the interval window nothing runs again…
    assert maybe_housekeeping(settings, state) is None
    # …and turning the policy off disables the pass entirely.
    settings.config.storage.retention_days = 0
    state.pop("last_monotonic")
    assert maybe_housekeeping(settings, state) is None


def test_run_due_passes_housekeeping_state(runtime_env, monkeypatch):
    import reeve.scheduler.runner as runner_mod
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    seen = {}

    def fake_housekeeping(settings, state):
        seen["called"] = state is not None
        return None

    monkeypatch.setattr(runner_mod, "maybe_housekeeping", fake_housekeeping)
    store = JobStore(None)
    state: dict = {"last_monotonic": 0.0}
    run_due(store, make_settings(runtime_env.name), running=set(), housekeeping_state=state)
    assert seen["called"] is True


def test_schedule_tool_accepts_model_and_context(tmp_path):
    from reeve.scheduler.store import JobStore as Store

    tool = build_schedule_tool(Store(tmp_path / "jobs.json"))
    result = tool.run(
        {"name": "бриф", "task": "сводка", "schedule": "ежедневно в 9:00",
         "model": "cheap", "context_from": "abc123"},
        tmp_path,
    )
    assert "Предложение" in result
    store = Store(tmp_path / "jobs.json")
    rows = store.proposals()
    assert rows and rows[0]["model"] == "cheap" and rows[0]["context_from"] == "abc123"
    job = store.approve_proposal(rows[0]["id"])
    assert job.model == "cheap" and job.context_from == "abc123"


# ------------------------------------------------- re-runs and interrupted runs


def _transient_provider(calls, text="Провайдер вернул HTTP 503: overloaded", kind=None):
    """A provider that fails the run with the given wall, every time.

    The error carries the kind the real provider sets for that status:
    the loop records it, and the taxonomy reads it rather than the text.
    """
    import re

    from reeve.providers.base import ProviderError
    from reeve.providers.errors import kind_for_status

    found = re.search(r"HTTP (\d+)", text)
    status = int(found.group(1)) if found else None
    if kind is None:
        kind = kind_for_status(status, text).value if status is not None else "unknown"

    def make(settings, model=None):
        calls.append(1)
        return FakeProvider([ProviderError(text, kind=kind, status_code=status)])

    return make


def _force_retry_due(store, name):
    """Pull the armed re-run moment into the past, as time passing would."""
    job = store.get(name)
    job.retry_at = (datetime.now() - timedelta(minutes=1)).strftime(_TIME_FORMAT)
    store._save()


def test_transient_failure_before_any_tool_arms_a_bounded_rerun(runtime_env, monkeypatch):
    """A provider outage at fire time costs the slot minutes, not a day —
    and the re-runs are bounded: two, with growing delays."""
    import reeve.runtime as runtime

    calls: list[int] = []
    monkeypatch.setattr(runtime, "make_provider", _transient_provider(calls))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    notes: list[str | None] = []

    settings = make_settings(runtime_env)
    assert run_due(store, settings, running=set(), notify=lambda j, r: notes.append(r.error)) == 1
    armed = store.get("утро")
    assert armed.last_status == "retrying" and armed.retry_count == 1 and armed.retry_at
    assert "повтор в" in armed.last_error
    # The owner hears why the slot produced nothing yet.
    assert len(notes) == 1 and "повтор" in (notes[0] or "")
    # While armed, the job is due only at the re-run moment — not at its
    # next regular slot a minute later.
    assert store.due(datetime.now() + timedelta(minutes=2)) == []
    assert [j.name for j in store.due(datetime.now() + timedelta(minutes=6))] == ["утро"]

    _force_retry_due(store, "утро")
    assert run_due(store, settings, running=set()) == 1
    second = store.get("утро")
    assert second.retry_count == 2  # the second and last re-run
    moment = datetime.strptime(second.retry_at, _TIME_FORMAT)
    assert timedelta(minutes=14) < moment - datetime.now() <= timedelta(minutes=16)

    _force_retry_due(store, "утро")
    assert run_due(store, settings, running=set()) == 1
    final = store.get("утро")
    assert final.last_status == "error" and final.retry_at == "" and final.retry_count == 0
    assert len(calls) == 3  # the fire + two re-runs, nothing more


def test_rerun_ends_in_success_and_clears_itself(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", _transient_provider([]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    settings = make_settings(runtime_env)
    run_due(store, settings, running=set())
    assert store.get("утро").last_status == "retrying"

    _force_retry_due(store, "утро")
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("сводка")]))
    assert run_due(store, settings, running=set()) == 1
    fresh = store.get("утро")
    assert fresh.last_status == "ok" and fresh.retry_at == "" and fresh.retry_count == 0
    assert fresh.next_run_at > "2000-01-01"  # back on its regular schedule


def test_rerun_is_durable_across_a_scheduler_restart(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    monkeypatch.setattr(runtime, "make_provider", _transient_provider([]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    run_due(store, make_settings(runtime_env), running=set())
    reopened = JobStore(runtime_env / "jobs.json")  # a new scheduler process
    job = reopened.get("утро")
    assert job.last_status == "retrying" and job.retry_count == 1 and job.retry_at


def test_no_rerun_once_a_tool_has_run(runtime_env, monkeypatch):
    """A tool went through the guard: a re-run could repeat its effect."""
    import reeve.runtime as runtime
    from reeve.providers.base import ProviderError

    def make(settings, model=None):
        return FakeProvider(
            [assistant_tool("list_files", {}, call_id="c"), ProviderError("HTTP 503: down", kind="server")]
        )

    monkeypatch.setattr(runtime, "make_provider", make)
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    run_due(store, make_settings(runtime_env), running=set())
    fresh = store.get("утро")
    assert fresh.last_status == "error" and fresh.retry_at == "" and fresh.retry_count == 0


def test_non_transient_failures_get_no_rerun(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    store = JobStore(runtime_env / "jobs.json")
    for text in ("Провайдер вернул HTTP 401: ключ не принят", "что-то новенькое"):
        calls: list[int] = []
        monkeypatch.setattr(runtime, "make_provider", _transient_provider(calls, text))
        if store.get("утро") is not None:
            store.remove("утро")
        add_past_due_job(store, runtime_env)
        run_due(store, make_settings(runtime_env), running=set())
        fresh = store.get("утро")
        assert fresh.last_status == "error" and fresh.retry_at == ""


def test_a_stalled_answer_before_any_tool_gets_a_rerun(runtime_env, monkeypatch):
    """The provider's stream died mid-answer with no tool run: the moment was
    bad, not the job — the re-run is armed, by the error's own kind."""
    import reeve.runtime as runtime

    calls: list[int] = []
    monkeypatch.setattr(
        runtime, "make_provider",
        _transient_provider(calls, text="Поток ответа остановился: 120 с без новых фрагментов.",
                            kind="stalled"),
    )
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    run_due(store, make_settings(runtime_env), running=set())
    armed = store.get("утро")
    assert armed.last_status == "retrying" and armed.retry_count == 1 and armed.retry_at
    assert len(calls) == 1


def test_once_job_waits_for_its_rerun_then_leaves(runtime_env, monkeypatch):
    """A one-shot that hit an outage is not lost — and does not fire twice."""
    import reeve.runtime as runtime

    calls: list[int] = []
    monkeypatch.setattr(runtime, "make_provider", _transient_provider(calls))
    store = JobStore(runtime_env / "jobs.json")
    job = store.add(name="разок", run_at="2099-01-01T10:00", task="т", workdir=runtime_env)
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    settings = make_settings(runtime_env)
    run_due(store, settings, running=set())
    waiting = store.get("разок")
    assert waiting.enabled is True and waiting.last_status == "retrying"
    assert store.due(datetime.now()) == []  # its moment is past, yet it waits

    _force_retry_due(store, "разок")
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([assistant_text("готово")]))
    assert run_due(store, settings, running=set()) == 1
    done = store.get("разок")
    assert done.last_status == "ok" and done.enabled is False and done.retry_at == ""


def test_once_job_whose_reruns_ran_out_leaves_with_an_error(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    calls: list[int] = []
    monkeypatch.setattr(runtime, "make_provider", _transient_provider(calls))
    store = JobStore(runtime_env / "jobs.json")
    job = store.add(name="разок", run_at="2099-01-01T10:00", task="т", workdir=runtime_env)
    store.mark_result(job.id, status="ok", next_run_at=datetime(2000, 1, 1))
    settings = make_settings(runtime_env)
    run_due(store, settings, running=set())
    _force_retry_due(store, "разок")
    run_due(store, settings, running=set())
    _force_retry_due(store, "разок")
    run_due(store, settings, running=set())
    done = store.get("разок")
    assert done.enabled is False and done.last_status == "error" and done.retry_at == ""
    assert len(calls) == 3


def test_interrupted_run_is_reaped_not_lost(runtime_env, monkeypatch):
    """A scheduler died mid-run: the next pass under the jobs lock records
    the attempt as interrupted — it is not re-run, the owner is told."""
    from types import SimpleNamespace

    import reeve.runtime as runtime

    def never(settings, model=None):  # the job must not run again
        raise AssertionError("an interrupted run was re-run")

    monkeypatch.setattr(runtime, "make_provider", never)
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    # The dead scheduler got as far as marking the run started.
    store.mark_running("утро", next_run_at=datetime.now() + timedelta(hours=1))
    assert store.get("утро").last_status == "running"

    told: list[tuple[str, bool]] = []
    incidents = SimpleNamespace(
        record_failure=lambda job_id, error, now: (told.append((error, True)), None)[1],
    )
    notes: list[str | None] = []
    lines: list[tuple[str, str]] = []
    assert run_due(
        store, make_settings(runtime_env), running=set(),
        log=lambda job, status, brief: lines.append((status, brief)),
        notify=lambda j, r: notes.append(r.error), incidents=incidents,
    ) == 0
    fresh = store.get("утро")
    assert fresh.last_status == "interrupted" and "результат неизвестен" in fresh.last_error
    assert len(notes) == 1 and "прерван" in (notes[0] or "")
    assert len(told) == 1  # booked as an incident
    assert lines[0][0] == "interrupted"


def test_running_job_of_this_process_is_not_reaped(runtime_env):
    store = JobStore(runtime_env / "jobs.json")
    job = add_past_due_job(store, runtime_env)
    store.mark_running(job.id, next_run_at=datetime.now() + timedelta(hours=1))
    assert store.reap_interrupted({job.id}) == []
    assert store.get("утро").last_status == "running"


def test_interrupted_once_job_is_switched_off(runtime_env):
    """Its moment is already past: left on, it would fire a second time."""
    store = JobStore(runtime_env / "jobs.json")
    job = store.add(name="разок", run_at="2099-01-01T10:00", task="т", workdir=runtime_env)
    store.mark_running(job.id, next_run_at=datetime.now())
    reaped = store.reap_interrupted()
    assert [j.name for j in reaped] == ["разок"]
    assert store.get("разок").enabled is False


def test_run_is_marked_running_at_its_start(runtime_env, monkeypatch):
    """On disk the attempt is visible while it runs — that is what the
    reaper reads when the process dies."""
    import reeve.scheduler.runner as runner_mod
    from reeve.core.loop import LoopResult

    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    seen: list[str] = []

    def fake_run(job, settings):
        seen.append(JobStore(runtime_env / "jobs.json").get("утро").last_status)
        return LoopResult(final_text="готово", completed=True, exit_reason="final_text")

    monkeypatch.setattr(runner_mod, "run_job", fake_run)
    assert run_due(store, make_settings(runtime_env), running=set()) == 1
    assert seen == ["running"]
    assert store.get("утро").last_status == "ok"


# ------------------------------------------------------------- job notepad

def _capture_provider(holder):
    def make(settings, model=None):
        holder.append(FakeProvider([assistant_text("готово")]))
        return holder[-1]

    return make


def test_the_notepad_rides_into_every_run(runtime_env, monkeypatch):
    """A cursor written through the CLI reaches the job's next run as part
    of its prompt."""
    import reeve.runtime as runtime
    from reeve.scheduler.notepad import JobNotepad, notepad_path_for

    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    settings = make_settings(runtime_env)
    settings.config.scheduler.path = str(runtime_env / "jobs.json")
    JobNotepad(notepad_path_for(store.path)).set("утро", "cursor", "файл-42.txt")
    holder: list = []
    monkeypatch.setattr(runtime, "make_provider", _capture_provider(holder))
    run_due(store, settings, running=set())
    prompt = holder[0].calls[0][-1].content
    assert "сделай сводку" in prompt  # the task itself is intact
    assert "Блокнот задания" in prompt
    assert "cursor: файл-42.txt" in prompt


def test_the_empty_notepad_still_teaches_the_mechanism(runtime_env, monkeypatch):
    import reeve.runtime as runtime

    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    settings = make_settings(runtime_env)
    settings.config.scheduler.path = str(runtime_env / "jobs.json")
    holder: list = []
    monkeypatch.setattr(runtime, "make_provider", _capture_provider(holder))
    run_due(store, settings, running=set())
    prompt = holder[0].calls[0][-1].content
    assert "Блокнот задания" in prompt and "set ключ значение" in prompt


def test_removing_a_job_clears_its_notepad(runtime_env):
    from typer.testing import CliRunner as _CliRunner

    from reeve.cli import app as cli_app
    from reeve.scheduler.notepad import JobNotepad, notepad_path_for

    env_file = runtime_env / "test.env"
    env_file.write_text("REEVE_API_KEY=k\nREEVE_BASE_URL=https://x/v1\nREEVE_MODEL=m\n", encoding="utf-8")
    config_file = runtime_env / "config.toml"
    config_file.write_text(
        f'[scheduler]\npath = "{(runtime_env / "jobs.json").as_posix()}"\n', encoding="utf-8"
    )
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    notepad = JobNotepad(notepad_path_for(store.path))
    notepad.set("утро", "cursor", "1")
    result = _CliRunner().invoke(
        cli_app, ["jobs", "rm", "утро", "--config", str(config_file), "--env-file", str(env_file)]
    )
    assert result.exit_code == 0, result.output
    assert notepad.notes("утро") == {}
