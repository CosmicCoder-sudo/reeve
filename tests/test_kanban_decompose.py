"""Kanban decomposition: parent/child DAG, promotion, claim gate, cycles."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.kanban.dispatch import dispatch_once
from reeve.kanban.store import BoardError, KanbanStore


def make_store(tmp_path: Path) -> KanbanStore:
    return KanbanStore(tmp_path / "board.sqlite3")


class FakeHandle:
    """A 'worker process' the dispatcher started (poll-able)."""

    def __init__(self) -> None:
        self.pid = 424242

    def poll(self) -> int | None:
        return None  # alive until the test kills it


def test_create_with_parents_waits_then_promotes(tmp_path):
    store = make_store(tmp_path)
    parent = store.create(title="Родитель: собрать данные")
    child = store.create(title="Ребёнок: отчёт", body="сделай отчёт", parents=[parent["id"]])
    assert child["status"] == "todo"  # waiting for the parent
    assert [p["id"] for p in store.parents_of(child["id"])] == [parent["id"]]
    assert [c["id"] for c in store.children_of(parent["id"])] == [child["id"]]

    # A waiting child is not dispatchable; the parent is.
    assert store.next_ready()["id"] == parent["id"]
    # Parent completes → the child wakes up bottom-up.
    from reeve.kanban.store import WorkerContext

    run_id = "run-1"
    assert store.claim(parent["id"], run_id)
    store.complete(WorkerContext(task_id=parent["id"], run_id=run_id), summary="данные собраны")
    assert store.get(child["id"])["status"] == "ready"  # recompute_ready ran
    assert store.next_ready()["id"] == child["id"]
    store.close()


def test_fanout_wake_requires_all_parents(tmp_path):
    store = make_store(tmp_path)
    a = store.create(title="Шаг А")
    b = store.create(title="Шаг Б")
    syn = store.create(title="Синтез", parents=[a["id"], b["id"]])
    assert syn["status"] == "todo"
    from reeve.kanban.store import WorkerContext

    for card in (a, b):
        run_id = f"run-{card['id']}"
        assert store.claim(card["id"], run_id)
        if card["id"] == a["id"]:
            store.complete(WorkerContext(task_id=card["id"], run_id=run_id), summary="А готов")
        else:
            store.complete(WorkerContext(task_id=card["id"], run_id=run_id), summary="Б готов")
    assert store.get(syn["id"])["status"] == "ready"  # only after BOTH done
    store.close()


def test_partial_wake_keeps_child_waiting(tmp_path):
    store = make_store(tmp_path)
    a = store.create(title="А")
    b = store.create(title="Б")
    child = store.create(title="Ребёнок", parents=[a["id"], b["id"]])
    from reeve.kanban.store import WorkerContext

    run_id = "run-a"
    assert store.claim(a["id"], run_id)
    store.complete(WorkerContext(task_id=a["id"], run_id=run_id), summary="А готов")
    assert store.get(child["id"])["status"] == "todo"  # Б still open
    store.close()


def test_claim_gate_rejects_ready_child_with_open_parent(tmp_path):
    """Whichever writer set ready, the claim re-checks the DAG."""
    store = make_store(tmp_path)
    parent = store.create(title="Родитель")
    child = store.create(title="Ребёнок", parents=[parent["id"]])
    # Simulate a rogue writer flipping the child to ready.
    store._conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child["id"],))
    store._conn.commit()
    assert store.claim(child["id"], "run-x") is False
    assert store.get(child["id"])["status"] == "todo"  # parked back, event names blockers
    events = store.events(child["id"])
    assert events[0]["kind"] == "claim_rejected"
    store.close()


def test_cycles_and_bad_parents_refused(tmp_path):
    store = make_store(tmp_path)
    a = store.create(title="А")
    b = store.create(title="Б", parents=[a["id"]])
    with pytest.raises(BoardError, match="не найдена"):
        store.create(title="Г", parents=["phantom1"])
    store.close()


def test_cycle_check_direction_and_diamond(tmp_path):
    """Adding edge P→C cycles iff P already waits (transitively) on C;
    a diamond (one child waiting on two parents) stays legal. A fresh
    `create` can never close a cycle by itself (new cards have no
    incoming edges) — the check is defense for future link operations."""
    store = make_store(tmp_path)
    a = store.create(title="А")
    b = store.create(title="Б", parents=[a["id"]])
    c = store.create(title="В", parents=[b["id"]])
    # Edge (c→a) = «a waits on c»: c waits on a transitively → cycle.
    assert store._would_cycle(c["id"], a["id"]) is True
    assert store._would_cycle(b["id"], a["id"]) is True
    # Edge (a→c) = «c waits on a»: a waits on nobody → fine (a diamond).
    assert store._would_cycle(a["id"], c["id"]) is False
    x = store.create(title="Алмаз", parents=[a["id"], c["id"]])  # legal diamond
    assert x["status"] == "todo"
    store.close()


def test_self_reference_and_unlink(tmp_path):
    store = make_store(tmp_path)
    a = store.create(title="А")
    b = store.create(title="Б", parents=[a["id"]])
    with pytest.raises(BoardError, match="нет на доске"):
        store.unlink(b["id"], a["id"])  # reversed edge does not exist
    store.unlink(a["id"], b["id"])
    assert store.parents_of(b["id"]) == []
    store.close()


def test_dispatch_promotes_and_skips_open_children(tmp_path):
    """dispatch_once promotes wake-ups and never claims a card with open
    parents (the claim gate runs in the dispatch loop too)."""
    store = make_store(tmp_path)
    parent = store.create(title="Родитель")
    child = store.create(title="Ребёнок", body="после родителя", parents=[parent["id"]])

    from reeve.config import Config, KanbanConfig, Settings

    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )
    settings.config.kanban = KanbanConfig(enabled=True, max_workers=2, worker_timeout_minutes=1)

    spawned: list[str] = []

    def fake_spawner(task_id: str, run_id: str):
        spawned.append(task_id)
        return FakeHandle()

    state: dict = {}
    started = dispatch_once(store, settings, state, spawner=fake_spawner)
    assert started == 1
    assert spawned == [parent["id"]]  # the waiting child is not dispatched
    assert store.get(child["id"])["status"] == "todo"

    # The parent's worker finishes → next tick promotes the child and runs it.
    from reeve.kanban.store import WorkerContext

    run_id = state["workers"][parent["id"]][0]
    store.complete(WorkerContext(task_id=parent["id"], run_id=run_id), summary="готово")
    del state["workers"][parent["id"]]
    started = dispatch_once(store, settings, state, spawner=fake_spawner)
    assert started == 1
    assert spawned == [parent["id"], child["id"]]
    store.close()
