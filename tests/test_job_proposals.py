"""Cron proposals: the model proposes, the owner approves or rejects."""

from __future__ import annotations

import pytest

from reeve.scheduler.store import JobError, JobStore


def test_proposal_lifecycle(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    p = store.add_proposal(
        name="сводка", task="сделай сводку", workdir=str(tmp_path), schedule="ежедневно в 9:00"
    )
    assert p["id"] and p["schedule"] == "ежедневно в 9:00"
    assert len(store.proposals()) == 1
    # The proposal is not a job: the scheduler must not run it.
    assert store.get("сводка") is None

    job = store.approve_proposal(p["id"])
    assert job.name == "сводка"
    assert store.get("сводка") is not None
    assert store.proposals() == []  # converted, not duplicated
    # The proposal survives save/load (visible to the CLI).
    store2 = JobStore(tmp_path / "jobs.json")
    assert store2.proposals() == []


def test_proposal_survives_reacross_save_load(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add_proposal(name="напоминание", task="т", workdir="w", every_minutes=30)
    reopened = JobStore(tmp_path / "jobs.json")
    rows = reopened.proposals()
    assert len(rows) == 1 and rows[0]["every_minutes"] == 30
    job = reopened.approve_proposal(rows[0]["id"])
    assert job.interval_minutes == 30  # the interval normalized on approval
    assert reopened.proposals() == []


def test_duplicate_names_refused(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    store.add(name="существующее", task="т", workdir="w", every_minutes=10)
    store.add_proposal(name="новое", task="т", workdir="w", every_minutes=10)
    with pytest.raises(JobError, match="уже существует"):
        store.add_proposal(name="существующее", task="т", workdir="w", every_minutes=10)
    with pytest.raises(JobError, match="уже существует"):
        store.add_proposal(name="новое", task="т", workdir="w", every_minutes=10)


def test_reject_removes(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    p = store.add_proposal(name="лишнее", task="т", workdir="w", schedule="по будням в 9am")
    removed = store.reject_proposal(p["id"])
    assert removed["name"] == "лишнее"
    assert store.proposals() == []
    with pytest.raises(JobError, match="не найдено"):
        store.reject_proposal(p["id"])


def test_proposal_requires_one_schedule_form(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(JobError, match="Ровно одна форма"):
        store.add_proposal(name="пустое", task="т", workdir="w")




def test_long_lived_store_sees_foreign_approval(tmp_path):
    """The scheduler holds one JobStore across ticks; an approval made
    through another instance (serve RPC, the schedule tool) must reach
    it without a restart."""
    scheduler = JobStore(tmp_path / "jobs.json")
    assert scheduler.all() == []

    desktop = JobStore(tmp_path / "jobs.json")
    desktop.add_proposal(name="сводка", task="т", workdir="w", every_minutes=30)
    desktop.approve_proposal(desktop.proposals()[0]["id"])

    assert [job.name for job in scheduler.all()] == ["сводка"]

