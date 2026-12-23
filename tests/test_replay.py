"""Replay tests: the event ring, events_since windows, and the open-request
snapshot that lets a restarted client re-render pending guard questions."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.server_events import EventRing


# ------------------------------------------------------------- ring core


def test_record_stamps_monotonic_seq():
    ring = EventRing()
    first = ring.record("s1", {"tool": "read_file"})
    second = ring.record("s1", {"tool": "write_file"})
    assert second == first + 1
    assert first >= 1


def test_since_returns_newer_frames_only():
    ring = EventRing()
    for index in range(5):
        ring.record("s1", {"tool": f"t{index}"})
    payload = ring.since("s1", 3)  # seen up to seq 3 (t2)
    assert payload["latest_seq"] == 5
    assert [e["tool"] for e in payload["events"]] == ["t3", "t4"]
    assert payload["truncated"] is False


def test_since_truncated_when_watermark_below_ring():
    """The watermark is older than the oldest kept frame → refetch, not a
    hole-y tail."""
    ring = EventRing(maxlen=4)
    for index in range(10):
        ring.record("s1", {"tool": f"t{index}"})  # ring keeps t6..t9 (seq 7..10)
    payload = ring.since("s1", 2)
    assert payload["truncated"] is True
    assert payload["latest_seq"] == 10


def test_ring_is_bounded():
    ring = EventRing(maxlen=8)
    for index in range(30):
        ring.record("s1", {"tool": f"t{index}"})
    payload = ring.since("s1", 0)
    assert len(payload["events"]) <= 8


def test_migrate_keeps_epoch_and_seq():
    """The ring follows the dialog's materialized session id; the client
    watermark stays valid (same epoch, same monotonic seqs)."""
    ring = EventRing()
    for index in range(3):
        ring.record("default", {"tool": f"t{index}"})
    before = ring.snapshot("default")
    ring.migrate("default", "sess-9")
    assert ring.snapshot("default") == {"latest_seq": 0, "epoch": ""}
    after = ring.snapshot("sess-9")
    assert after == before  # epoch and seq carried over
    payload = ring.since("sess-9", 0)
    assert [e["tool"] for e in payload["events"]] == ["t0", "t1", "t2"]
    # New frames keep counting from where the migration left off.
    ring.record("sess-9", {"tool": "next"})
    assert ring.snapshot("sess-9")["latest_seq"] == 4


def test_migrate_into_existing_ring_merges_monotonic():
    ring = EventRing()
    ring.record("a", {"tool": "a1"})
    ring.record("a", {"tool": "a2"})
    ring.record("b", {"tool": "b1"})
    ring.migrate("a", "b")
    payload = ring.since("b", 0)
    assert payload["latest_seq"] == 3
    assert [e["tool"] for e in payload["events"]] == ["b1", "a1", "a2"]
    seqs = [e["seq"] for e in payload["events"]]
    assert seqs == sorted(seqs)  # monotonic after the merge


def test_current_turn_found_by_key(tmp_path):
    """A reloaded client finds the running turn by session key."""
    from test_replay import make_server as _unused  # noqa: F401 — reuse conftest-less import

    dispatcher = make_server(tmp_path)
    runner = dispatcher._turns
    runner.arm_heartbeat = lambda *a, **k: None
    key = dispatcher._sessions.new_session()
    # Plant a running turn the way start() does, without a real provider.
    with runner._lock:
        runner._turns["turn-7"] = {
            "status": "running", "session_id": key, "session_key": key,
            "loop": object(),
        }
    assert runner.current_turn(key)["turn_id"] == "turn-7"
    assert runner.current_turn("другая")["turn_id"] is None


def test_oversized_frame_skips_storage_but_advances_seq():
    ring = EventRing()
    big = {"tool": "read_file", "result": "x" * 20_000}
    seq = ring.record("s1", big)
    payload = ring.since("s1", seq - 1)
    assert payload["latest_seq"] == seq  # the watermark moved
    assert payload["events"] == []       # but the frame is not stored


def test_unknown_key_and_epoch_isolation():
    ring = EventRing()
    assert ring.since("нет", 0) == {"events": [], "latest_seq": 0, "truncated": False, "epoch": ""}
    ring.record("s1", {"tool": "t"})
    snap = ring.snapshot("s1")
    assert snap["latest_seq"] == 1 and snap["epoch"]
    assert ring.snapshot("s2") == {"latest_seq": 0, "epoch": ""}


# ------------------------------------------------------ server wiring


def make_server(tmp_path):
    from reeve.config import Config, Settings
    from reeve.server import RpcDispatcher

    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="fake-model",
    )
    # Storage under tmp: the tests never touch the real home.
    from reeve.storage import Storage

    dispatcher = RpcDispatcher.__new__(RpcDispatcher)
    dispatcher._settings = settings
    dispatcher._storage = Storage(tmp_path / "s.sqlite3")
    from reeve.server import SessionRegistry, TurnRunner

    dispatcher._sessions = SessionRegistry(settings, dispatcher._storage)
    dispatcher._turns = TurnRunner(dispatcher._sessions)
    return dispatcher


def test_events_recorded_into_ring_and_replayed(tmp_path):
    """A turn's tool events land in the ring; events_since returns the tail."""
    dispatcher = make_server(tmp_path)
    registry = dispatcher._sessions
    key = registry.new_session()
    registry.record_turn_event(key, {"tool": "_turn", "status": "started"})
    registry.record_turn_event(key, {"tool": "read_file", "status": "executed"})
    payload = registry.events_since(key, 0)
    assert payload["latest_seq"] == 2
    assert payload["events"][0]["status"] == "started"
    assert payload["open_requests"] == []


def test_open_requests_snapshot_and_answer(tmp_path):
    """A pending guard approval survives as an open request; after the
    answer it disappears from the snapshot."""
    dispatcher = make_server(tmp_path)
    registry = dispatcher._sessions
    registry.new_session()
    # Simulate the confirm() bookkeeping for a question awaiting the owner.
    import threading

    approval_id = "abcd1234"
    event = threading.Event()
    registry._approvals[approval_id] = {
        "id": approval_id, "event": event, "answer": False, "question": "записать файл?",
    }
    open_requests = registry.open_requests()
    assert open_requests == [{"id": approval_id, "kind": "approval", "question": "записать файл?"}]
    registry.answer_approval(approval_id, True)
    assert registry.open_requests() == []


def sys_path_setup():
    import sys

    root = Path(__file__).parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
