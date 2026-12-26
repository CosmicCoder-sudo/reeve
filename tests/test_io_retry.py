"""Storage reconnect: a long-lived server survives external checkpointing
(side process removes -shm → its writes fail with IOERR until reconnect)."""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest
from pathlib import Path

from reeve.providers.base import ChatMessage  # noqa: E402
from reeve.storage import Storage, _anchors, _ensure_anchor  # noqa: E402


def test_write_survives_stale_shm_mapping(tmp_path):
    """After the raw connection is broken (the external-checkpoint
    failure shape), the next write reconnects and lands."""
    storage = Storage(tmp_path / "io.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    # Break the raw connection the way a stale -shm mapping does:
    # any execute fails with "disk I/O error".
    storage._conn.close()

    storage.add_message(sid, ChatMessage(role="user", content="после поломки"))
    rows = storage.get_messages(sid)
    assert any(m.content == "после поломки" for m in rows)
    storage.close()


def test_reads_also_reconnect(tmp_path):
    storage = Storage(tmp_path / "io2.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.add_message(sid, ChatMessage(role="user", content="текст"))
    storage._conn.close()  # break
    assert storage.get_messages(sid)[0].content == "текст"
    storage.close()


def _flaky_opener(monkeypatch, fail_first: int = 1):
    """Patch the module opener to fail with IOERR `fail_first` times."""
    import sys as _sys
    import reeve.storage as storage_mod

    real_open = storage_mod._open_connection_raw
    state = {"n": 0}

    def flaky(path, allow_shm_drop=True):
        state["n"] += 1
        if state["n"] <= fail_first:
            raise sqlite3.OperationalError("disk I/O error")
        return real_open(path, allow_shm_drop=allow_shm_drop)

    monkeypatch.setattr(storage_mod, "_open_connection_raw", flaky)
    return state


def test_reconnect_keeps_shm_while_sibling_alive(tmp_path, monkeypatch):
    """The desperate -shm removal must not fire while a sibling connection
    is alive on the same path: unlinking poisons the sibling's mapping and
    both connections start an IOERR ping-pong (seen live: the multi-loop
    server never recovered until restart)."""
    db = tmp_path / "sib.sqlite3"
    a = Storage(db)
    b = Storage(db)
    sid = a.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")

    state = _flaky_opener(monkeypatch)
    a._conn.close()  # closed-database shape → heal via reconnect
    a.add_message(sid, ChatMessage(role="user", content="широкий ход"))

    assert state["n"] >= 2  # the IOERR retry path actually ran
    assert db.with_name("sib.sqlite3-shm").exists()  # NOT removed: sibling alive
    rows = b.get_messages(sid)  # the sibling never noticed the heal
    assert any(m.content == "широкий ход" for m in rows)
    a.close()
    b.close()


def test_reconnect_may_drop_shm_when_alone(tmp_path, monkeypatch):
    """Without siblings the old desperate -shm removal stays available."""
    db = tmp_path / "solo.sqlite3"
    s = Storage(db)
    sid = s.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")

    _flaky_opener(monkeypatch)
    s._conn.close()
    s.add_message(sid, ChatMessage(role="user", content="один"))
    assert any(m.content == "один" for m in s.get_messages(sid))
    s.close()


def test_open_with_siblings_settles_then_heals_stale_shm(tmp_path):
    """Live shape: the server holds sibling connections while an external
    process leaves a stale -shm — a fresh open sees malformed, retries
    through the settle window, and the -shm drop then heals EVERYONE
    (staying stuck would surface the error to the owner)."""
    import time as _time

    import reeve.storage as storage_mod

    db = tmp_path / "stale.sqlite3"
    s0 = Storage(db)
    sid = s0.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    s0.add_message(sid, ChatMessage(role="user", content="живые данные"))

    real_connect = sqlite3.connect
    attempts = {"n": 0}

    class _StaleFirst:
        def __init__(self, conn) -> None:
            self._conn = conn
            self._n = 0

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def executescript(self, script):
            self._n += 1
            attempts["n"] += 1
            if self._n <= 2:
                raise sqlite3.OperationalError("database disk image is malformed")
            return self._conn.executescript(script)

    def flaky_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if attempts["n"] < 2:  # only the first two opens hit the stale index
            return _StaleFirst(conn)
        return conn

    monkeypatch = None
    import unittest.mock as _mock

    with _mock.patch.object(storage_mod.sqlite3, "connect", flaky_connect):
        s = storage_mod.Storage(db)
    rows = s.get_messages(sid)
    assert any(m.content == "живые данные" for m in rows)
    assert attempts["n"] >= 2  # a retry actually ran and the heal landed
    s.close()
    s0.close()


def test_open_heals_transient_malformed_by_dropping_shm(tmp_path, monkeypatch):
    """A fresh open that reads «database disk image is malformed» while a
    stale -shm exists is the same stale-index signature as IOERR: the
    -shm is dropped and the open retried (seen live: the same path passes
    quick_check seconds later once the server released it)."""
    import reeve.storage as storage_mod

    db = tmp_path / "mal.sqlite3"
    s0 = Storage(db)
    sid = s0.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    s0.add_message(sid, ChatMessage(role="user", content="здоровая база"))
    s0.close()

    stale_shm = db.with_name("mal.sqlite3-shm")
    # Full-size garbage: a truncated -shm under a live mmap is SIGBUS
    # territory; the real poison is stale CONTENT, not a shorter file.
    stale_shm.write_bytes(b"stale-index" + b"\x00" * 32700)

    real_connect = sqlite3.connect
    state = {"n": 0}

    class _FlakyConn:
        def __init__(self, conn) -> None:
            self._conn = conn
            self._n = 0

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def executescript(self, script):
            self._n += 1
            if self._n == 1:
                raise sqlite3.OperationalError("database disk image is malformed")
            return self._conn.executescript(script)

    def flaky_connect(*args, **kwargs):
        state["n"] += 1
        conn = real_connect(*args, **kwargs)
        if state["n"] == 1:
            return _FlakyConn(conn)
        return conn

    monkeypatch.setattr(storage_mod.sqlite3, "connect", flaky_connect)
    s = storage_mod.Storage(db)  # the malformed open heals via the -shm drop
    rows = s.get_messages(sid)
    assert any(m.content == "здоровая база" for m in rows)
    assert state["n"] >= 2  # the retry actually ran — only the malformed
    # branch unlinks the -shm, so the heal path was taken by construction.
    s.close()


def test_not_a_database_reconnects_and_retries(tmp_path):
    """«file is not a database» (a long-lived connection reading a -shm a
    sibling's fresh open replaced) is a reconnectable shape: the first
    failing call heals and the retry lands. A genuinely broken file
    surfaces the original error after the retry also fails."""
    storage = Storage(tmp_path / "notadb.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")

    state = {"failed": False}
    real = storage._conn

    class FlakyConn:
        """The failure shape: the first statement reads a garbage -shm."""

        def execute(self, *args, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                raise sqlite3.DatabaseError("file is not a database")
            return real.execute(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(real, name)

    storage._conn = FlakyConn()
    storage.add_message(sid, ChatMessage(role="user", content="после notadb"))
    rows = storage.get_messages(sid)
    assert any(m.content == "после notadb" for m in rows)
    assert state["failed"] is True  # the heal path really ran
    storage.close()


def test_storage_init_retries_transient_damage(tmp_path, monkeypatch):
    """StorageDamaged on the FIRST connect attempt (a heal race with a
    sibling) rides out one patient retry round; the second attempt
    builds normally."""
    import sys as _sys
    import reeve.storage as storage_mod

    real_open = storage_mod._open_connection_raw
    attempts = {"n": 0}

    def flaky_open(path, allow_shm_drop=True):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise storage_mod.StorageDamaged("race lost once")
        return real_open(path, allow_shm_drop=allow_shm_drop)

    monkeypatch.setattr(storage_mod, "_open_connection_raw", flaky_open)
    monkeypatch.setattr(storage_mod.time, "sleep", lambda s: None)
    storage = Storage(tmp_path / "retry.sqlite3")
    assert attempts["n"] == 2  # failed once, retry built it
    storage.close()

    # Both attempts failing still raises honestly.
    monkeypatch.setattr(storage_mod, "_open_connection_raw",
                        lambda path, allow_shm_drop=True: (_ for _ in ()).throw(
                            storage_mod.StorageDamaged("really broken")))
    with pytest.raises(storage_mod.StorageDamaged):
        Storage(tmp_path / "retry2.sqlite3")


def test_orphaned_file_detection(tmp_path):
    """A connection left writing into a replaced file (the silent
    degradation: no errors, nothing lands) is detected by the health
    probe; a healthy connection passes it."""
    storage = Storage(tmp_path / "orphan.sqlite3")
    assert storage.health_probe() is True
    # Replace the file under the connection: the old inode is orphaned.
    real = tmp_path / "orphan.sqlite3"
    real.unlink()
    fresh = sqlite3.connect(real)
    fresh.executescript("CREATE TABLE IF NOT EXISTS t(x)")
    fresh.commit()
    fresh.close()
    assert storage.health_probe() is False
    storage.close()


def test_loop_recovers_after_file_replacement(tmp_path):
    """Turn 1 under a replaced file: warning + auto-recovery; turn 2
    persists into the real file again (no lingering session-lost)."""
    from fake_provider import FakeProvider, assistant_text

    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.tools import build_registry

    db = tmp_path / "recover.sqlite3"
    storage = Storage(db)
    workdir = tmp_path / "work"
    workdir.mkdir()
    loop = AgentLoop(
        provider=FakeProvider([assistant_text("ход один"), assistant_text("ход два")]),
        registry=build_registry(),
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),
        storage=storage,
        system_prompt="Ты — Рив.",
        workdir=workdir,
    )
    # Replace the file under the live connection (the wedge shape):
    # the replacement carries the FULL schema, like the real file does.
    import shutil

    valid_copy = tmp_path / "valid-copy.sqlite3"
    shutil.copy(db, valid_copy)
    db.unlink()
    shutil.copy(valid_copy, db)
    # The real wedge deletes the side files too (serve holds them open,
    # the path inodes are gone): the old connection's WAL appends then
    # land in an orphaned file nobody reads.
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)

    r1 = loop.run("первый ход")
    # The pre-turn probe rebuilt the connection BEFORE the writes: the
    # turn succeeds cleanly, no loss, no warning at all.
    assert r1.completed
    assert "НЕ сохранился" not in r1.final_text
    conn = sqlite3.connect(db)
    n = conn.execute("SELECT count(*) FROM messages WHERE content LIKE '%первый ход%'").fetchone()[0]
    conn.close()
    assert n >= 1  # turn 1's transcript landed in the real file

    r2 = loop.run("второй ход")
    assert r2.completed
    assert "НЕ сохранился" not in r2.final_text  # healthy again
    # Turn 2's transcript really landed in the real file on disk.
    conn = sqlite3.connect(db)
    n = conn.execute("SELECT count(*) FROM messages WHERE content LIKE '%второй ход%'").fetchone()[0]
    conn.close()
    assert n >= 1
    storage.close()


def test_locked_reconnects_and_retries(tmp_path):
    """«database is locked» (a stale -shm view reporting busy that is
    not really there) is a reconnectable shape: heal, then the retry
    lands."""
    storage = Storage(tmp_path / "locked.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    state = {"failed": False}
    real = storage._conn

    class FlakyConn:
        def execute(self, *args, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                raise sqlite3.OperationalError("database is locked")
            return real.execute(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(real, name)

    storage._conn = FlakyConn()
    storage.add_message(sid, ChatMessage(role="user", content="после locked"))
    rows = storage.get_messages(sid)
    assert any(m.content == "после locked" for m in rows)
    assert state["failed"] is True
    storage.close()


def test_recover_all_rebuilds_every_instance(tmp_path):
    """The wedge wedges ALL Storage instances on the path; recover_all()
    re-attaches every one of them to the real file."""
    s1 = Storage(tmp_path / "all.sqlite3")
    s2 = Storage(tmp_path / "all.sqlite3")
    sid = s1.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    # The wedge: replace the file under both live connections.
    real = tmp_path / "all.sqlite3"
    real.unlink()
    fresh = sqlite3.connect(real)
    fresh.executescript("CREATE TABLE IF NOT EXISTS t(x)")
    fresh.commit()
    fresh.close()
    assert s1.health_probe() is False
    assert s2.health_probe() is False

    rebuilt = Storage.recover_all()
    assert rebuilt >= 2
    assert s1.health_probe() is True
    assert s2.health_probe() is True
    # Both instances write into the real file now.
    s1.create_session(mode="chat", workdir="w", model="m", provider="p")
    conn = sqlite3.connect(real)
    n = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
    conn.close()
    assert n >= 1
    s1.close(); s2.close()


def test_anchor_rebuilds_when_side_files_vanish(tmp_path):
    """The anchor's -shm view went orphaned (the side files were deleted
    under it): the next _ensure_anchor leaks the stale anchor and
    attaches a fresh one — whose DMS then keeps the files alive."""
    storage = Storage(tmp_path / "anchor.sqlite3")
    # Force an anchor, then delete its side files (the wedge shape).
    storage_mod = sys.modules["reeve.storage"]
    assert storage_mod._anchors  # the anchor exists for this path
    os.unlink(str(tmp_path / "anchor.sqlite3-shm"))
    key = str((tmp_path / "anchor.sqlite3").resolve())
    assert storage_mod._anchors[key] is not None

    storage_mod._ensure_anchor(key)
    # A NEW anchor connection replaced the stale one (leaked, not closed).
    fresh = storage_mod._anchors[key]
    assert fresh.execute("PRAGMA user_version").fetchone() is not None
    # The fresh anchor holds the DMS: the -wal/-shm files materialize.
    storage.create_session(mode="chat", workdir="w", model="m", provider="p")
    assert (tmp_path / "anchor.sqlite3-wal").exists()
    storage.close()


def test_pre_turn_probe_rebuilds_orphaned_connection(tmp_path):
    """The pre-turn probe detects the orphaned connection and rebuilds
    it BEFORE the turn's writes - the owner's message lands."""
    import reeve.storage as storage_mod

    db = tmp_path / "pre.sqlite3"
    storage = Storage(db)
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    # Orphan the connection: replace the file under it.
    db.unlink()
    fresh = sqlite3.connect(db)
    fresh.executescript("CREATE TABLE IF NOT EXISTS t(x)")
    fresh.commit()
    fresh.close()
    assert storage.health_probe() is False

    # The loop's pre-turn probe path: recover_all + re-probe.
    from reeve.storage import Storage as S

    S.recover_all()
    assert storage.health_probe() is True
    sid2 = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.add_message(sid2, ChatMessage(role="user", content="после восстановления"))
    rows = storage.get_messages(sid2)
    assert any(m.content == "после восстановления" for m in rows)
    storage.close()
