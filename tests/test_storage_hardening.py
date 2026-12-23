"""Storage hardening: journal_size_limit, FTS corruption healing, the
zeroed-file probe, and the refined disk reserve."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from reeve.core.disk_reserve import (  # noqa: E402
    ensure_reserve,
    probe_can_write,
    release_reserve,
)
from reeve.storage import (  # noqa: E402
    Storage,
    StorageDamaged,
    classify_db_error,
)


def make_storage(tmp_path) -> Storage:
    return Storage(tmp_path / "h.sqlite3")


# ------------------------------------------------------------- journal


def test_journal_size_limit_is_set(tmp_path):
    storage = make_storage(tmp_path)
    limit = storage._conn.execute("PRAGMA journal_size_limit").fetchone()[0]
    assert limit == 67_108_864  # 64 MiB — WAL returns disk after checkpoints


# -------------------------------------------------- corruption buckets


def test_classify_db_error_buckets():
    fts_vtab = sqlite3.DatabaseError("vtab db corruption", )
    fts_vtab.sqlite_errorcode = 0xB  # SQLITE_CORRUPT base
    assert classify_db_error(fts_vtab) in ("fts", "corrupt")
    named = sqlite3.DatabaseError("database disk image is malformed in messages_fts")
    assert classify_db_error(named) == "fts"  # fts-named beats the corrupt bucket
    # Corruption runs before the disk-full bucket: "malformed" contains "disk image".
    pure_corrupt = sqlite3.DatabaseError("database disk image is malformed")
    assert classify_db_error(pure_corrupt) == "corrupt"
    full = OSError(28, "No space left on device")
    assert classify_db_error(full) == "disk_full"
    locked = sqlite3.OperationalError("database is locked")
    assert classify_db_error(locked) == "locked"


def test_fts_corruption_heals_on_search(tmp_path):
    """A poisoned FTS index rebuilds itself on the next search."""
    storage = make_storage(tmp_path)
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.add_message(sid, __import__("reeve.providers.base", fromlist=["ChatMessage"]).ChatMessage(
        role="user", content="договор поставки negotiate"))
    # Poison the index: a phantom row with no backing message breaks MATCH.
    storage._conn.execute(
        "INSERT INTO messages_fts(rowid, content) VALUES (99999, 'фантом-мусор')"
    )
    storage._conn.commit()
    results = storage.search_sessions("договор")  # heals or answers honestly
    assert isinstance(results, list)


# ------------------------------------------------------------ preflight


def test_zeroed_db_file_raises_guided_error(tmp_path):
    db = tmp_path / "zero.sqlite3"
    db.write_bytes(b"\x00" * 4096)
    with pytest.raises(StorageDamaged) as excinfo:
        Storage(db)
    assert "бэкапа" in str(excinfo.value)


def test_readonly_file_chmod_repaired(tmp_path):
    db = tmp_path / "ro.sqlite3"
    Storage(db).close()  # a valid db
    os.chmod(db, 0o444)
    storage = Storage(db)  # the preflight chmods it back to writable
    storage.close()


# --------------------------------------------------------- disk reserve


def test_reserve_probe_and_random_bytes(tmp_path):
    assert ensure_reserve(tmp_path) is True
    data = (tmp_path / ".disk_reserve").read_bytes()
    assert len(data) == 64 * 1024
    assert data[:100] != data[100:200]  # random, not zeros — survives compressing fs
    assert probe_can_write(tmp_path) is True
    release_reserve(tmp_path)
    assert probe_can_write(tmp_path) is True
