"""Tests for the scheduler: cron parser, JSON job store, runner and CLI."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from reeve.scheduler.cron import matches, next_run, parse_cron
from reeve.scheduler.runner import run_due, run_job
from reeve.scheduler.store import JobError, JobStore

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

    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([assistant_text("сводка готова")]))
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

    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([ProviderError("нет сети")]))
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

    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([]))
    store = JobStore(runtime_env / "jobs.json")
    add_past_due_job(store, runtime_env)
    store.set_enabled("утро", False)
    assert run_due(store, make_settings(runtime_env), running=set()) == 0


@pytest.mark.integration
def test_run_due_notifies_with_result(runtime_env, monkeypatch):
    """The notify hook (used by gateways) receives every job with a result."""
    import reeve.runtime as runtime

    monkeypatch.setattr(
        runtime, "make_provider", lambda s: FakeProvider([assistant_text("сводка готова")])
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
    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([]))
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

    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([]))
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
        lambda s: FakeProvider(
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
def test_schedule_once_runs_due_job(cli_env, monkeypatch):
    import reeve.runtime as runtime
    from reeve.cli import app
    from reeve.scheduler.store import JobStore

    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([assistant_text("утренняя сводка")]))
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

    monkeypatch.setattr(runtime, "make_provider", lambda s: FakeProvider([assistant_text("готово вручную")]))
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
    assert "битый cron" in fresh.last_error
