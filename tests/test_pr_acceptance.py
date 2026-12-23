"""PR acceptance: contract parsing, decision matrix, the completion gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.kanban.pr_acceptance import (
    classify_check,
    collect_acceptance,
    make_gh_runner,
    parse_contract,
    resolve_pr_url,
)
from reeve.kanban.store import BoardError, KanbanStore, WorkerContext

SHA = "abc123def4567890abcdef1234567890abcd1234"
PR_URL = "https://github.com/acme/widgets/pull/42"


def fake_api(conclusions: dict[str, str], *, state="open", sha=SHA, merged=False, runs_sha=None):
    """A gh seam fixture: pulls/{n} + check-runs + statuses from dicts.
    `runs_sha` (default = sha) lets a test put the runs on an old head."""
    runs = [
        {"name": name, "head_sha": runs_sha or sha, "status": "completed", "conclusion": conclusion, "html_url": f"https://x/{name}"}
        for name, conclusion in conclusions.items()
    ]

    def api(parts: list[str]):
        tail = "/".join(parts)
        if "/pulls/" in tail:
            return {"state": state, "merged": merged, "head": {"sha": sha}}
        if "check-runs" in tail:
            return {"check_runs": runs, "total_count": len(runs)}
        if "statuses" in tail:
            return []
        raise AssertionError(f"unexpected endpoint {tail}")

    return api


def test_contract_parsing(tmp_path: Path):
    assert parse_contract("сделай thing\nACCEPT=local-only") == ("local-only", "local-only")
    assert parse_contract("ACCEPT=acme/widgets") == ("repo", "acme/widgets")
    assert parse_contract(f"ACCEPT={PR_URL}") == ("pr", PR_URL)
    assert parse_contract("без контракта") is None
    with pytest.raises(ValueError, match="не распознан"):
        parse_contract("ACCEPT=скоро")


def test_classify_matrix():
    head = {"head_sha": SHA, "status": "completed", "conclusion": "success"}
    assert classify_check(head, SHA) == "success"
    assert classify_check(head, "другойsha") == "stale"
    assert classify_check({**head, "status": "in_progress", "conclusion": None}, SHA) == "pending"
    assert classify_check({**head, "conclusion": "failure"}, SHA) == "failure"
    assert classify_check({**head, "conclusion": "timed_out"}, SHA) == "infra"


def test_collect_acceptance_verdicts():
    green = collect_acceptance(PR_URL, required=["CI"], api=fake_api({"CI": "success"}))
    assert green["ok"] is True and green["classification"] == "success"

    failing = collect_acceptance(PR_URL, required=["CI"], api=fake_api({"CI": "failure"}))
    assert failing["ok"] is False and failing["classification"] == "failure"

    stale = collect_acceptance(
        PR_URL, required=["CI"],
        api=fake_api({"CI": "success"}, sha="новыйsha", runs_sha=SHA),  # runs on the OLD head
    )
    assert stale["ok"] is False and stale["classification"] == "stale"  # old-head success never transfers

    closed = collect_acceptance(PR_URL, required=["CI"], api=fake_api({"CI": "success"}, state="closed"))
    assert closed["ok"] is False and closed["classification"] == "stale"

    merged = collect_acceptance(
        PR_URL, required=["CI"], api=fake_api({"CI": "success"}, state="closed", merged=True)
    )
    assert merged["ok"] is True

    missing_check = collect_acceptance(PR_URL, required=["CI", "lint"], api=fake_api({"CI": "success"}))
    assert missing_check["ok"] is False and missing_check["classification"] == "missing"


def test_completion_gate_refuses_and_records(tmp_path: Path):
    store = KanbanStore(tmp_path / "board.sqlite3")
    card = store.create(title="С PR", body="почини баг\nACCEPT=acme/widgets")
    from reeve.kanban.store import default_board_path  # noqa: F401  (import parity)

    calls: list[dict] = []

    def runner(args: dict) -> dict:
        calls.append(args)
        return {"ok": False, "classification": "failure", "detail": "CI: failure", "checks": []}

    store.acceptance_runner = runner
    run_id = "run-1"
    assert store.claim(card["id"], run_id)
    with pytest.raises(BoardError, match="PR-суждение failure"):
        store.complete(WorkerContext(task_id=card["id"], run_id=run_id), summary=f"готово: {PR_URL}")
    assert calls and calls[0]["pr_url"] == PR_URL  # the summary's PR was used
    assert store.get(card["id"])["status"] == "running"  # the card stays in flight
    events = store.events(card["id"])
    assert events[0]["kind"] == "pr_acceptance"  # the receipt is on the log


def test_completion_gate_green_passes_and_local_only_skips(tmp_path: Path):
    store = KanbanStore(tmp_path / "board.sqlite3")
    pr_card = store.create(title="С зелёным PR", body="ACCEPT=acme/widgets")
    store.acceptance_runner = lambda args: {"ok": True, "classification": "success", "detail": "PR open", "checks": []}
    run_id = "run-1"
    assert store.claim(pr_card["id"], run_id)
    done = store.complete(WorkerContext(task_id=pr_card["id"], run_id=run_id), summary=f"готово: {PR_URL}")
    assert done["status"] == "done"

    local = store.create(title="Локальная", body="правка конфига\nACCEPT=local-only")
    run2 = "run-2"
    assert store.claim(local["id"], run2)
    store2_done = store.complete(WorkerContext(task_id=local["id"], run_id=run2), summary="сделано без PR")
    assert store2_done["status"] == "done"  # no gate for local-only


def test_contract_without_runner_refuses_honestly(tmp_path: Path):
    store = KanbanStore(tmp_path / "board.sqlite3")
    card = store.create(title="PR без окружения", body="ACCEPT=acme/widgets")
    run_id = "run-1"
    assert store.claim(card["id"], run_id)
    with pytest.raises(BoardError, match="gh auth login"):
        store.complete(WorkerContext(task_id=card["id"], run_id=run_id), summary=f"готово {PR_URL}")


def test_gh_runner_is_offline_safe(monkeypatch):
    """The gh transport seam: subprocess is injectable; a gh failure is an
    honest ValueError, a green payload is a passing receipt."""
    import subprocess

    import reeve.kanban.pr_acceptance as pa

    class FakeCompleted:
        returncode = 0
        stdout = "{}"
        stderr = ""

    captured: list[list[str]] = []

    def fake_run(command, **kwargs):
        captured.append(command)
        tail = command[-1]
        if "pulls/" in tail:
            payload = {"state": "open", "merged": False, "head": {"sha": SHA}}
        elif "check-runs" in tail:
            payload = {"check_runs": [{"name": "CI", "head_sha": SHA, "status": "completed", "conclusion": "success"}]}
        else:
            payload = []
        FakeCompleted.stdout = __import__("json").dumps(payload)
        return FakeCompleted()

    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = make_gh_runner(["CI"])
    receipt = runner({"pr_url": PR_URL})
    assert receipt["ok"] is True
    assert captured and captured[0][0] == "gh"

    monkeypatch.setattr(subprocess, "run", lambda command, **k: (_ for _ in ()).throw(OSError("нет gh")))
    with pytest.raises(ValueError, match="gh не выполнился"):
        runner({"pr_url": PR_URL})
