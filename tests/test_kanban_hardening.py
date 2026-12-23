"""Kanban hardening: respawn guard, scheduled park, completion evidence."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from reeve.kanban.guard import (  # noqa: E402
    check_completion_evidence,
    respawn_decision,
    scheduled_until,
)


# ---------------------------------------------------------- respawn guard


def _run(status: str, summary: str = "", finished: str = "") -> dict:
    return {"status": status, "summary": summary, "finished_at": finished}


def test_rate_limit_blocks_before_auth():
    task = {"id": "t1"}
    runs = [_run("failed", "HTTP 429: Too Many Requests — api key stale?")]
    decision = respawn_decision(task, runs, now=datetime(2026, 12, 22, 3, 0))
    assert decision == "rate_limit_cooldown"  # quota text does not park under auth


def test_infra_and_auth_blockers():
    task = {"id": "t1"}
    infra = respawn_decision(task, [_run("failed", "воркер не запустился: OOM")],
                             now=datetime(2026, 12, 22))
    assert infra == "infrastructure_cooldown"
    auth = respawn_decision(task, [_run("failed", "HTTP 401 unauthorized")],
                            now=datetime(2026, 12, 22))
    assert auth == "blocker_auth"


def test_recent_success_blocks_within_window():
    task = {"id": "t1"}
    fresh = (datetime(2026, 12, 22, 10, 0)).strftime("%Y-%m-%dT%H:%M")
    runs = [_run("done", finished=fresh)]
    assert respawn_decision(task, runs, now=datetime(2026, 12, 22, 10, 30)) == "recent_success"
    # After the window the card goes again.
    assert respawn_decision(task, runs, now=datetime(2026, 12, 22, 12, 0)) is None


def test_no_runs_means_go():
    assert respawn_decision({"id": "t1"}, [], now=datetime(2026, 12, 22)) is None


# ---------------------------------------------------------- scheduled park


def test_scheduled_until_parse_and_near_miss():
    text = "перепроверить\nSCHEDULED_UNTIL=2026-12-25T09:30"
    assert scheduled_until(text) == datetime(2026, 12, 25, 9, 30)
    with pytest.raises(ValueError):
        scheduled_until("SCHEDULED_UNTIL=скоро после обеда")  # a near-miss fails loudly
    assert scheduled_until("без метки") is None


# ------------------------------------------------------- evidence gates


def test_completion_evidence_refuses_invented_refs():
    check_completion_evidence("сделано, см. t_abc123", {"t_abc123"})  # ok
    with pytest.raises(ValueError) as excinfo:
        check_completion_evidence("закрыл вместе с t_deadbee", set())
    assert "t_deadbee" in str(excinfo.value)


def test_completion_evidence_clean_prose_passes():
    check_completion_evidence("итог готов без ссылок", set())
