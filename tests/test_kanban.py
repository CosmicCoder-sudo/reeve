"""Kanban: store CAS/lifecycle, worker binding, dispatcher, worker turn."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.kanban.store import BoardError, KanbanStore, WorkerContext, worker_context_from_env  # noqa: E402
from reeve.kanban.tools import build_kanban_tools  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path, *, kanban=True) -> Settings:
    config = Config()
    config.kanban.enabled = kanban
    config.kanban.max_workers = 2
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.memory.path = str(tmp_path / "memory")
    return Settings(config=config, config_path=None, env_path=None, api_key="k", base_url="https://x/v1", model="m")


def board(tmp_path) -> KanbanStore:
    # Same path the runtime derives from settings — tools must see the board.
    from reeve.kanban.store import default_board_path

    return KanbanStore(default_board_path(tmp_path / "state" / "reeve.sqlite3"))


CTX = WorkerContext(task_id="t1", run_id="r1")


# ------------------------------------------------------------- store

def test_store_status_machine_and_cas(tmp_path):
    store = board(tmp_path)
    task = store.create(title="Собрать отчёт", body="данные в папке data")
    assert task["status"] == "ready"
    assert store.claim(task["id"], "r1") is True
    assert store.claim(task["id"], "r2") is False  # already running
    # A stale run cannot complete someone else's card.
    with pytest.raises(BoardError):
        store.complete(WorkerContext(task_id=task["id"], run_id="rX"), summary="мимо")
    done = store.complete(CTX.__class__(task_id=task["id"], run_id="r1"), summary="отчёт в data/report.md")
    assert done["status"] == "done"
    assert store.runs(task["id"])[0]["summary"] == "отчёт в data/report.md"


def test_store_complete_requires_summary(tmp_path):
    store = board(tmp_path)
    task = store.create(title="x")
    store.claim(task["id"], "r1")
    with pytest.raises(BoardError, match="Пустой итог"):
        store.complete(WorkerContext(task_id=task["id"], run_id="r1"), summary="  ")


def test_store_block_unblock(tmp_path):
    store = board(tmp_path)
    task = store.create(title="x")
    store.claim(task["id"], "r1")
    blocked = store.block(WorkerContext(task_id=task["id"], run_id="r1"), reason="нет исходных данных")
    assert blocked["status"] == "blocked" and blocked["block_reason"] == "нет исходных данных"
    unblocked = store.unblock(task["id"])
    assert unblocked["status"] == "ready"


def test_store_reclaim_circuit_breaker(tmp_path):
    store = board(tmp_path)
    task = store.create(title="падающая задача")
    store.claim(task["id"], "r1")
    store.reclaim(task["id"], "r1", status="failed", error="воркер умер")
    assert store.get(task["id"])["status"] == "ready"
    assert store.get(task["id"])["consecutive_failures"] == 1
    for i in range(2, 4):
        store.claim(task["id"], f"r{i}")
        store.reclaim(task["id"], f"r{i}", status="failed", error="воркер умер")
    assert store.get(task["id"])["status"] == "blocked"  # three in a row → breaker
    # A successful run after manual unblock resets the counter.
    store.unblock(task["id"])
    store.claim(task["id"], "r9")
    done = store.complete(WorkerContext(task_id=task["id"], run_id="r9"), summary="в этот раз вышло")
    assert done["consecutive_failures"] == 0


# -------------------------------------------------------------- tools

def test_worker_tools_refuse_unbound_caller(tmp_path, monkeypatch):
    monkeypatch.delenv("REEVE_KANBAN_TASK", raising=False)
    monkeypatch.delenv("REEVE_KANBAN_RUN_ID", raising=False)
    store = board(tmp_path)
    create, list_tool, show, unblock, complete, block, heartbeat = build_kanban_tools(store)
    assert "только воркеру" in complete.run({"summary": "x"}, tmp_path)
    assert "только воркеру" in block.run({"reason": "x"}, tmp_path)
    # Orchestrator surface works without any binding.
    assert "создана" in create.run({"title": "карточка из чата", "body": "сделать"}, tmp_path)
    assert "Карточек: 1" in list_tool.run({}, tmp_path)


def test_worker_binding_comes_from_env(tmp_path, monkeypatch):
    store = board(tmp_path)
    task = store.create(title="x")
    store.claim(task["id"], "r42")
    monkeypatch.setenv("REEVE_KANBAN_TASK", task["id"])
    monkeypatch.setenv("REEVE_KANBAN_RUN_ID", "r42")
    assert worker_context_from_env() == WorkerContext(task_id=task["id"], run_id="r42")
    create, list_tool, show, unblock, complete, block, heartbeat = build_kanban_tools(store)
    assert "закрыта" in complete.run({"summary": "итог"}, tmp_path)
    assert store.get(task["id"])["status"] == "done"


# ---------------------------------------------------------- dispatcher

class FakeHandle:
    """Popen stand-in: poll() flips to the set exit code when told."""

    def __init__(self, pid: int = 1000) -> None:
        self.pid = pid
        self.exit_code: int | None = None

    def poll(self) -> int | None:
        return self.exit_code

    def kill(self) -> None:
        self.exit_code = -9


def test_dispatch_claims_up_to_max_workers(tmp_path):
    store = board(tmp_path)
    settings = make_settings(tmp_path)
    settings.config.kanban.max_workers = 2
    store.create(title="один"); store.create(title="два"); store.create(title="три")
    state: dict = {}
    handles: list[FakeHandle] = []

    def spawn(task_id, run_id):
        handle = FakeHandle(pid=2000 + len(handles))
        handles.append(handle)
        return handle

    started = 0
    started += __import__("reeve.kanban.dispatch", fromlist=["dispatch_once"]).dispatch_once(
        store, settings, state, spawner=spawn
    )
    started += __import__("reeve.kanban.dispatch", fromlist=["dispatch_once"]).dispatch_once(
        store, settings, state, spawner=spawn
    )
    assert started == 2  # max_workers, not three
    statuses = {t["id"]: t["status"] for t in store.list()}
    assert list(statuses.values()).count("running") == 2
    assert list(statuses.values()).count("ready") == 1


def test_dispatch_reaps_dead_worker(tmp_path):
    from reeve.kanban.dispatch import dispatch_once

    store = board(tmp_path)
    settings = make_settings(tmp_path)
    store.create(title="умирающая")
    state: dict = {}
    handle = FakeHandle()
    dispatch_once(store, settings, state, spawner=lambda t, r: handle)
    handle.exit_code = 1  # the worker died without completing
    # The next tick reaps the dead run AND re-dispatches the same card
    # (reap and fill happen in one pass) — with a fresh run.
    old_run = next(iter(state["workers"]))
    dispatch_once(store, settings, state, spawner=lambda t, r: FakeHandle(pid=3000))
    task = store.list()[0]
    assert task["status"] == "running"
    assert task["consecutive_failures"] == 1
    assert task["current_run_id"] != old_run
    assert len(store.runs(task["id"])) == 2


def test_dispatch_timeout_reclaim(tmp_path, monkeypatch):
    from reeve.kanban.dispatch import dispatch_once

    store = board(tmp_path)
    settings = make_settings(tmp_path)
    settings.config.kanban.worker_timeout_minutes = 1
    store.create(title="долгая")
    state: dict = {}
    dispatch_once(store, settings, state, spawner=lambda t, r: FakeHandle())
    # Age the worker beyond the timeout.
    task_id = next(iter(state["workers"]))
    run_id, handle, started = state["workers"][task_id]
    state["workers"][task_id] = (run_id, handle, started - 3600)
    dispatch_once(store, settings, state, spawner=lambda t, r: (_ for _ in ()).throw(AssertionError("no spawn")))
    assert store.get(task_id)["status"] == "ready"
    assert store.runs(task_id)[0]["status"] == "timed_out"


def test_board_disabled_is_noop(tmp_path):
    from reeve.kanban.dispatch import dispatch_once

    store = board(tmp_path)
    settings = make_settings(tmp_path)
    settings.config.kanban.enabled = False
    assert dispatch_once(store, settings, {}, spawner=lambda t, r: FakeHandle()) == 0


# ---------------------------------------------------- worker end-to-end

def test_worker_run_completes_card(tmp_path, monkeypatch):
    store = board(tmp_path)
    settings = make_settings(tmp_path)
    task = store.create(title="свести выгрузку", body="файлы в data/, итог в data/summary.md")
    store.claim(task["id"], "r-e2e")
    monkeypatch.setenv("REEVE_KANBAN_TASK", task["id"])
    monkeypatch.setenv("REEVE_KANBAN_RUN_ID", "r-e2e")
    provider = FakeProvider([
        assistant_tool("kanban_complete", {"summary": "сводка записана в data/summary.md"}),
        assistant_text("готово"),
    ])
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: provider)
    from reeve.kanban.dispatch import run_worker_task

    result = run_worker_task(task["id"], settings, store)
    assert result.completed is True
    final = store.get(task["id"])
    assert final["status"] == "done"
    assert "data/summary.md" in store.runs(task["id"])[0]["summary"]
    # The worker saw the task prompt and the completion instruction.
    sent = provider.calls[0][-1].content
    assert "свести выгрузку" in sent and "kanban_complete" in sent


def test_worker_unknown_task_is_error(tmp_path):
    from reeve.kanban.dispatch import run_worker_task

    with pytest.raises(ValueError, match="не найдена"):
        run_worker_task("нет-такой", make_settings(tmp_path), board(tmp_path))
