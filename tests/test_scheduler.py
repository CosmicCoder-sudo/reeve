"""Tests for the scheduler: cron parser, JSON job store."""

from __future__ import annotations

from datetime import datetime

import pytest

from reeve.scheduler.cron import matches, next_run, parse_cron
from reeve.scheduler.store import JobError, JobStore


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
