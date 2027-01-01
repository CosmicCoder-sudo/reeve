"""Timezone pin for cron jobs (offline, no network).

The schedule's wall-clock words belong to the owner's zone, not the
host's; a pinned job iterates its cron in that zone and comes back as
a naive local moment.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.scheduler.store import JobError, JobStore, next_moment, schedule_label  # noqa: E402


def make_store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "jobs.json")


def local_tz():
    return datetime.now().astimezone().tzinfo


def in_zone(naive_local: datetime, zone_name: str) -> datetime:
    return naive_local.replace(tzinfo=local_tz()).astimezone(ZoneInfo(zone_name))


def test_cron_in_pinned_zone(tmp_path):
    store = make_store(tmp_path)
    job = store.add(name="brief", task="сделай бриф", workdir=tmp_path, cron="0 9 * * *", timezone="Asia/Vladivostok")
    after = datetime.now().astimezone().replace(tzinfo=None)
    nxt = next_moment(job, after)
    assert in_zone(nxt, "Asia/Vladivostok").hour == 9
    assert in_zone(nxt, "Asia/Vladivostok").minute == 0


def test_no_pin_stays_local(tmp_path):
    store = make_store(tmp_path)
    job = store.add(name="brief", task="сделай бриф", workdir=tmp_path, cron="0 9 * * *")
    after = datetime.now().astimezone().replace(tzinfo=None)
    nxt = next_moment(job, after)
    assert nxt.hour == 9 and nxt.minute == 0


def test_invalid_zone_refuses_at_creation(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(JobError, match="неизвестный часовой пояс"):
        store.add(name="bad", task="x", workdir=tmp_path, cron="0 9 * * *", timezone="Europe/Не-Существует")


def test_pin_on_interval_refuses(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(JobError, match="только к cron"):
        store.add(name="tick", task="x", workdir=tmp_path, every_minutes=30, timezone="Europe/Moscow")


def test_pin_on_once_refuses(tmp_path):
    store = make_store(tmp_path)
    moment = datetime.now().astimezone().replace(tzinfo=None) + timedelta(minutes=5)
    with pytest.raises(JobError, match="только к cron"):
        store.add(
            name="once",
            task="x",
            workdir=tmp_path,
            run_at=(moment.isoformat(timespec="minutes")),
            timezone="Europe/Moscow",
        )


def test_label_shows_the_pin(tmp_path):
    store = make_store(tmp_path)
    job = store.add(name="brief", task="x", workdir=tmp_path, cron="5 7 * * *", timezone="Europe/Moscow")
    assert "(Europe/Moscow)" in schedule_label(job)
    plain = store.add(name="plain", task="x", workdir=tmp_path, cron="5 7 * * *")
    assert "(" not in schedule_label(plain)


def test_proposal_carries_the_timezone_to_approval(tmp_path):
    store = make_store(tmp_path)
    proposal = store.add_proposal(
        name="agent-brief", task="бриф", workdir=tmp_path, cron="0 9 * * *", timezone="Asia/Novosibirsk"
    )
    assert proposal["timezone"] == "Asia/Novosibirsk"
    job = store.approve_proposal(proposal["id"])
    assert job.timezone == "Asia/Novosibirsk"
    after = datetime.now().astimezone().replace(tzinfo=None)
    assert in_zone(next_moment(job, after), "Asia/Novosibirsk").hour == 9


def test_proposal_with_bad_timezone_refuses_at_approval(tmp_path):
    store = make_store(tmp_path)
    proposal = store.add_proposal(
        name="agent-bad", task="x", workdir=tmp_path, cron="0 9 * * *", timezone="Mars/Olympus"
    )
    with pytest.raises(JobError, match="неизвестный часовой пояс"):
        store.approve_proposal(proposal["id"])


def test_dst_gap_year_of_next_moment_never_raises(tmp_path):
    store = make_store(tmp_path)
    job = store.add(name="berlin", task="x", workdir=tmp_path, cron="30 2 * * *", timezone="Europe/Berlin")
    cursor = datetime(2027, 3, 1, 12, 0)
    for _ in range(400):  # crosses the DST gap and the overlap twice
        following = next_moment(job, cursor)
        assert following > cursor
        cursor = following
