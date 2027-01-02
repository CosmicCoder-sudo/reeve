"""Reeve storage: SQLite (stdlib sqlite3).

Sessions, messages (role/content/tool calls), tool events and per-turn
token usage. The data stays on the owner's machine; only the request to
the chosen model leaves it.

Full-text search over messages uses an FTS5 external-content table synced
by triggers; if the local SQLite build lacks FTS5 the rest of the storage
works as before and search reports it gracefully.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from reeve.providers.base import ChatMessage, Usage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    mode       TEXT NOT NULL,
    workdir    TEXT NOT NULL,
    model      TEXT NOT NULL,
    provider   TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    pinned     INTEGER NOT NULL DEFAULT 0,
    archived   INTEGER NOT NULL DEFAULT 0,
    context_state TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL REFERENCES sessions(id),
    seq          INTEGER NOT NULL,
    role         TEXT NOT NULL,
    content      TEXT,
    tool_calls   TEXT,
    tool_call_id TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    tool_name  TEXT NOT NULL,
    arguments  TEXT NOT NULL,
    result     TEXT NOT NULL,
    status     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL REFERENCES sessions(id),
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    total_tokens  INTEGER NOT NULL,
    api_calls     INTEGER NOT NULL,
    completed     INTEGER NOT NULL,
    exit_reason   TEXT NOT NULL,
    seconds       REAL NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    workdir    TEXT NOT NULL UNIQUE,
    pinned     INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

# FTS5 over message content: external-content table (no duplicated text),
# kept in sync by triggers. Created lazily — a SQLite build without FTS5
# degrades to "search unavailable", everything else keeps working.
_SCHEMA_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    content='messages',
    content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE OF content ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_spill(path: Path, record: dict[str, Any]) -> None:
    """Last-resort JSONL rescue when the database refuses writes.

    The agent loop calls this with the record it could not persist (a
    locked, corrupted or replaced database file); the JSONL sits next to
    the database so nothing written during the session is lost even when
    SQLite itself is unusable. Failures here are swallowed — there is
    nowhere left to report to.

    A full disk gets one second chance: the pre-allocated reserve file
    is unlinked (unlink works when writes do not) and the record retried.
    """
    from reeve.core.disk_reserve import is_disk_full, release_reserve

    for attempt in range(2):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"spilled_at": _now(), **record}, ensure_ascii=False)
            with Path(path).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            return
        except OSError as exc:
            if attempt == 0 and is_disk_full(exc):
                release_reserve(path.parent)  # takes the directory
                continue
            return


@dataclass(frozen=True)
class ToolEventRecord:
    tool_name: str
    arguments: dict[str, Any]
    result: str
    status: str
    # Per-call telemetry (reference-core style): None on rows written before v4.
    duration_ms: int | None = None
    output_bytes: int | None = None
    action_class: str | None = None


@dataclass(frozen=True)
class TurnRecord:
    input_tokens: int
    output_tokens: int
    total_tokens: int
    api_calls: int
    completed: bool
    exit_reason: str
    seconds: float


@dataclass(frozen=True)
class SearchResult:
    """One full-text hit over past sessions."""

    session_id: str
    created_at: str
    role: str
    snippet: str
    content: str
    seq: int = 0  # the hit's position — session_read(around_seq=…) scrolls here


class SearchError(Exception):
    """FTS query could not be executed (syntax or the index)."""


class StorageDamaged(sqlite3.DatabaseError):
    """The database file itself is unusable (empty, zeroed, unwritable) —
    a guided-recovery message, not a traceback.

    A sqlite3.DatabaseError subclass on purpose: every existing
    «catch DatabaseError → spill» path keeps working uniformly, and a
    damaged file is exactly the failure class the spill exists for."""


def classify_db_error(exc: BaseException) -> str:
    """A failure bucket for a sqlite error, ordered honestly.

    FTS-scoped damage first: a rebuildable index is not a lost database
    (SQLITE_CORRUPT_VTAB, or the text names the messages_fts objects).
    Corruption runs BEFORE the disk-full bucket — "database disk image
    is malformed" contains the word "disk" and otherwise reads as free
    space. Buckets: fts | corrupt | disk_full | locked | readonly | other.
    """
    import errno as _errno

    text = str(exc).lower()
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and code & 0xFF == 11:  # SQLITE_CORRUPT (vtab subtype rides the high bits)
        vtab = code & 0xFF00 != 0
        return "fts" if vtab or "fts" in text else "corrupt"
    if "fts" in text and ("corrupt" in text or "malformed" in text or "vtab" in text):
        return "fts"
    if "malformed" in text or "corrupt" in text or "not a database" in text:
        return "corrupt"
    if getattr(exc, "errno", None) in (_errno.ENOSPC, _errno.EDQUOT) or "no space left" in text or "disk quota" in text:
        return "disk_full"
    if "locked" in text or "busy" in text:
        return "locked"
    if "readonly" in text or "read-only" in text or "attempt to write a readonly" in text:
        return "readonly"
    return "other"
    """Full-text search unavailable (SQLite build without FTS5)."""


def fts5_available() -> bool:
    """Does this SQLite build ship FTS5?"""
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE probe_fts USING fts5(x)")
        conn.close()
        return True
    except sqlite3.OperationalError:
        return False


_TOKEN_RE = re.compile(r"\w{2,}", re.UNICODE)
_TERM_CHARS_RE = re.compile(r"[\w]+", re.UNICODE)
_FTS_OPERATORS = {"AND", "OR", "NOT", "NEAR"}


def _sanitize_fts_query(query: str) -> str:
    """Reduce a user query to a safe FTS5 MATCH expression.

    Supported syntax (an honest subset of FTS5): quoted "exact phrases",
    AND / OR / NOT operators, `prefix*` wildcards, parentheses; bare words
    are joined by AND (more precise than the old OR-everything). Any term
    content outside [word chars] is dropped, so FTS5 metacharacters can
    neither crash the query nor smuggle syntax. When nothing parseable
    remains, the query degrades to the old OR-of-words form instead of
    failing.
    """
    tokens: list[str] = []
    for match in re.finditer(r'"([^"]*)"|(\([\s\w"*]+\))|([^\s()"]+)', query):
        phrase, group_paren, word = match.group(1), match.group(2), match.group(3)
        if phrase is not None:
            cleaned = " ".join(_TERM_CHARS_RE.findall(phrase))
            if cleaned:
                tokens.append(f'"{cleaned}"')
        elif group_paren is not None:
            tokens.append(group_paren)
        elif word is not None:
            upper = word.upper()
            if upper in _FTS_OPERATORS and word.isalpha():
                tokens.append(upper)
                continue
            if word.endswith("*"):
                stem = "".join(_TERM_CHARS_RE.findall(word[:-1]))
                if stem:
                    tokens.append(f"{stem}*")  # FTS5 prefix: bare token + star
                continue
            cleaned = " ".join(_TERM_CHARS_RE.findall(word))
            if cleaned:
                tokens.append(f'"{cleaned}"')
    if not tokens:
        return ""
    # Insert implicit ANDs between neighboring terms (… NOT x AND y reads wrong).
    combined: list[str] = []
    for token in tokens:
        if (
            combined
            and combined[-1] not in _FTS_OPERATORS - {"NEAR"}
            and combined[-1] != "("
            and token not in _FTS_OPERATORS
            and token != ")"
        ):
            combined.append("AND")
        combined.append(token)
    expression = " ".join(combined)
    try:
        # Validate by compiling: a broken expression falls back to OR-words.
        probe = sqlite3.connect(":memory:")
        probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        probe.execute("SELECT * FROM t WHERE t MATCH ?", (expression,))
        probe.close()
        return expression
    except sqlite3.Error:
        return _OR_fallback(query)


def _OR_fallback(query: str) -> str:
    tokens = _TOKEN_RE.findall(query)
    return " OR ".join(f'"{token}"' for token in tokens)


def _locked(method):
    """Serialize a Storage operation across threads (RLock — reentrant),
    surviving external checkpointing: when a side process checkpoints and
    removes the -shm under a long-lived server, its writes fail with
    "disk I/O error" — the connection is rebuilt once and the operation
    retried instead of failing the turn."""

    def wrapper(self, *args, **kwargs):
        with self._lock:
            try:
                return method(self, *args, **kwargs)
            except sqlite3.Error as exc:
                # Reconnectable shapes: IOERR from a stale -shm mapping
                # (external checkpoint removed it under us), the
                # closed-connection error, and "file is not a database" —
                # a long-lived connection reading a -shm that a sibling's
                # fresh open replaced. All heal by rebuilding; a genuinely
                # damaged file fails the retry too and surfaces honestly.
                text = str(exc).lower()
                if (
                    "disk i/o error" in text
                    or "closed database" in text
                    or "closed connection" in text
                    or "not a database" in text
                    or "database is locked" in text
                ):
                    self._reconnect()
                    try:
                        return method(self, *args, **kwargs)
                    except sqlite3.Error as retry_exc:
                        # The retry failed too — surface the ORIGINAL sqlite
                        # error so callers (the spill path) classify it.
                        raise exc from retry_exc
                raise

    return wrapper


def _shm_removal_safe(path: Path, exclude: "Storage | None" = None) -> bool:
    """True when no sibling Storage of this process is alive on `path`.

    Deleting the `-shm` while another live connection keeps its mapping is
    a poison handshake: the sibling loses its coordination state, fails
    with IOERR, reconnects — and its own heal recreates the damage for us
    (seen live: the multi-loop server never recovered until restart). The
    desperate removal stays only for the single-connection case.
    """
    registry = _live_storages.get(str(path))
    if not registry:
        return True
    for sibling in list(registry):
        if sibling is not exclude and not sibling._closed:
            return False
    return True


_live_storages: dict[str, "weakref.WeakSet[Storage]"] = {}

# Per-process anchor connections: one never-closed WAL connection per
# database path. SQLite deletes -wal/-shm when the LAST connection
# closes — and a stale/broken -shm can make a closing connection
# misjudge that, deleting the shared files under LIVE siblings (the
# delegate child's close wedging the parent's dialog). With an anchor
# alive, no close in this process is ever "the last one" mid-run; the
# OS cleans everything at process exit, when it is genuinely last.
_anchors: dict[str, sqlite3.Connection] = {}


_ANCHOR_CAP = 64


def _ensure_anchor(path: Path) -> None:
    """Open (once per path per process) a connection that is never
    closed: the dead-man switch keeping sqlite from deleting the shared
    -wal/-shm while any sibling is alive.

    The anchor also self-heals: if its view went orphaned (the side
    files were deleted and recreated at the path while it held the old
    inodes — the silent-loss shape), a fresh connection still works but
    the anchor's DMS lock is invisible to everyone. Detection: the -shm
    file missing from disk while the anchor is attached means exactly
    that — the stale anchor is leaked (never closed: its close would
    unlink the current files) and a fresh one takes over."""
    key = str(path)
    shm_path = Path(str(path) + "-shm")
    conn = _anchors.get(key)
    if conn is not None and shm_path.exists():
        try:
            conn.execute("SELECT 1")
            return  # alive and attached to the live side files
        except sqlite3.Error:
            pass  # broken anchor — rebuild it
    # The anchor is stale (its side files vanished from the path): leak
    # it and open a fresh one. No close — its unlink would hit the
    # current files.
    try:
        conn = sqlite3.connect(path, check_same_thread=False)
        # The -shm on disk may itself be garbage (the wedge state): the
        # removal is the cure — every healthy connection re-attaches.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("SELECT 1")  # force the -shm attach now, not lazily
        _anchors[key] = conn
    except sqlite3.DatabaseError:
        try:
            conn.close()
        except Exception:
            pass
        Path(str(path) + "-shm").unlink(missing_ok=True)
        try:
            conn = sqlite3.connect(path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("SELECT 1")
            _anchors[key] = conn
        except sqlite3.Error:
            pass  # no anchor is strictly better than a broken one
    except sqlite3.Error:
        pass  # no anchor is strictly better than a broken one
    finally:
        # fd hygiene: cap the anchor registry (each anchor holds 3-4 fds
        # forever; past FD_SETSIZE select()-based code breaks).
        while len(_anchors) > _ANCHOR_CAP:
            oldest_key = next(iter(_anchors))
            oldest = _anchors.pop(oldest_key)
            try:
                oldest.close()
            except sqlite3.Error:
                pass


class Storage:
    """Local SQLite database; opens eagerly and creates the schema itself.

    The connection is cross-thread (`check_same_thread=False`) and every
    operation is serialized by an internal lock — the local JSON-RPC
    server serves requests from worker threads.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._preflight()
        self._lock = threading.RLock()
        self._closed = False
        # The connect dance (settle/drop -shm) can lose a race against a
        # sibling's own heal mid-flight — one patient retry round rides
        # out the window before declaring the file damaged.
        for attempt in range(2):
            try:
                self._conn = _open_connection_raw(
                    self._path, allow_shm_drop=_shm_removal_safe(self._path, exclude=self)
                )
                break
            except StorageDamaged:
                if attempt == 1:
                    raise
                time.sleep(0.3)
        _live_storages.setdefault(str(self._path), weakref.WeakSet()).add(self)
        _ensure_anchor(self._path)
        self._post_connect()
        # The disk-full reserve sits next to the database from day one:
        # on ENOSPC it is unlinked so the spill can still land.
        from reeve.core.disk_reserve import ensure_reserve

        ensure_reserve(self._path.parent)

    @property
    def path(self) -> Path:
        """The database file path (the spill file lives next to it)."""
        return self._path

    # Secret hygiene: bound by the runtime from settings (None = shape-only
    # rules); every persisted text passes through it on the way in.
    redactor: Any = None

    @property
    def spill_path(self) -> Path:
        """JSONL rescue file for records the database refused."""
        return Path(str(self._path) + ".spill.jsonl")

    def _migrate_sessions_v3(self) -> None:
        """Sessions gain title/pinned (v3): add the columns to older databases."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(sessions)")}
        if "title" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
        if "pinned" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        if "archived" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        if "context_state" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN context_state TEXT NOT NULL DEFAULT ''")
        # Projects created before pinning existed gain the column the same way.
        pcolumns = {row[1] for row in self._conn.execute("PRAGMA table_info(projects)")}
        if "pinned" not in pcolumns:
            self._conn.execute("ALTER TABLE projects ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 3:
            self._conn.execute("PRAGMA user_version = 3")
        self._migrate_tool_events_v4()
        self._conn.commit()

    def _migrate_tool_events_v4(self) -> None:
        """tool_events gain per-call telemetry columns (v4): duration_ms,
        output_bytes, action_class — NULL on rows written before v4."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(tool_events)")}
        for column, decl in (
            ("duration_ms", "REAL"),
            ("output_bytes", "INTEGER"),
            ("action_class", "TEXT"),
        ):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE tool_events ADD COLUMN {column} {decl}")
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 4:
            self._conn.execute("PRAGMA user_version = 4")

    def _migrate_messages_v6(self) -> None:
        """messages gain the images column (v6): base64 parts as JSON —
        NULL on rows written before vision existed."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(messages)")}
        if "images" not in columns:
            self._conn.execute("ALTER TABLE messages ADD COLUMN images TEXT")
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 6:
            self._conn.execute("PRAGMA user_version = 6")

    def _preflight(self) -> None:
        """Startup hygiene before the first connection.

        A read-only db/-wal/-shm is chmod-repaired (chmod(2) only — an
        open+close would drop POSIX locks another process holds). A
        garbage/zeroed header surfaces as StorageDamaged from the connect
        path (the NOTADB wrap below).
        """
        for suffix in ("", "-wal", "-shm"):
            file_path = Path(str(self._path) + suffix)
            if not file_path.exists():
                continue
            try:
                with file_path.open("r+b"):
                    pass
            except PermissionError:
                try:
                    os.chmod(file_path, 0o600)  # chmod(2): no open/close side effects
                    with file_path.open("r+b"):
                        pass
                except OSError as exc:
                    raise StorageDamaged(
                        f"нет права записи в {file_path} ({exc}) — исправьте "
                        "владельца/права вручную, база открываться не будет"
                    ) from exc

    @staticmethod
    def _looks_zeroed(file_path: Path) -> bool:
        """A header of pure zeros (or an empty file) — silent total loss."""
        try:
            with file_path.open("rb") as handle:
                head = handle.read(16)
        except OSError:
            return False
        return len(head) < 16 or not any(head)

    def set_context_state(self, session_id: str, state_json: str) -> None:
        """Persist the compression counters (a small JSON blob)."""
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET context_state = ? WHERE id = ?", (state_json, session_id)
            )
            self._conn.commit()

    def quick_check(self) -> str:
        """SQLite's own integrity verdict for this database ("ok" when healthy).

        Used by `reeve doctor`: a torn page or a corrupt -wal shows here
        long before a user-visible failure does.
        """
        try:
            row = self._conn.execute("PRAGMA quick_check").fetchone()
            return (row[0] if row else "").strip()
        except sqlite3.DatabaseError:
            return ""

    @_locked
    def health_probe(self) -> bool:
        """True when this connection still sees the real database file.

        A connection whose -wal/-shm were replaced on disk (the silent
        degradation: every write "succeeds" into an orphaned deleted
        inode and nothing ever lands) raises no errors — the only honest
        test is a marker written through THIS connection and read back
        through a fresh one. Uses PRAGMA user_version (a header field,
        no tables involved).
        """
        import os as _os

        # Random, not time-based: a replaced/copied file may carry the
        # previous marker of the same second — random bits cannot collide.
        marker = int.from_bytes(_os.urandom(4), "little") & 0x7FFFFFFF or 1
        try:
            self._conn.execute(f"PRAGMA user_version = {marker}")
            # The marker must be ON DISK: a pending transaction would hide
            # it from the fresh reader and fake a failure.
            self._conn.commit()
            probe = sqlite3.connect(self._path)
            try:
                seen = probe.execute("PRAGMA user_version").fetchone()[0]
            finally:
                probe.close()
        except sqlite3.Error:
            return False
        return seen == marker

    def recover(self) -> bool:
        """Rebuild this connection against the real file and re-probe.

        The cure for the silent degradation (an orphaned -wal mapping):
        a fresh connect opens the actual file on disk — the old fd still
        points at the deleted inode and cannot be healed in place.
        Returns whether the rebuilt connection passes the health probe.
        """
        try:
            self._reconnect()
        except sqlite3.Error:
            return False
        # The anchor may be orphan-mapped as well (its DMS lock lives in
        # a deleted -shm inode, invisible to fresh connections) —
        # replace it. The old anchor is LEAKED, never closed: its close
        # would checkpoint-and-delete the fresh -wal/-shm the rebuild
        # just created (the live-caught self-poison).
        old_anchor = _anchors.pop(str(self._path), None)
        if old_anchor is not None:
            self._close_protected(old_anchor)
        _ensure_anchor(self._path)
        return self.health_probe()

    def _close_protected(self, conn: sqlite3.Connection) -> None:
        """Close a connection without letting sqlite unlink the live
        -wal/-shm: a stale-mapped connection misjudges "am I the last"
        (its -shm view may be a deleted inode) and its close would
        checkpoint-and-unlink the CURRENT side files - the amplifier of
        the wedge class. The side files are moved aside for the instant
        of the close and moved back; the connection checkpoints into its
        own main-db fd, which is exactly where its data belongs."""
        wal = Path(str(self._path) + "-wal")
        shm = Path(str(self._path) + "-shm")
        uniq = f".protect.{os.getpid()}.{time.monotonic_ns()}"
        moved: list[Path] = []
        for p in (wal, shm):
            try:
                os.rename(p, str(p) + uniq)
                moved.append(p)
            except OSError:
                continue
        try:
            conn.close()
        except sqlite3.Error:
            pass
        for p in moved:
            try:
                os.rename(str(p) + uniq, p)
            except OSError:
                pass

    _shared: dict[str, "Storage"] = {}

    @classmethod
    def shared(cls, path: str | Path) -> "Storage":
        """The per-path-per-process singleton: serve's loops all share
        ONE connection per database. This eliminates the sibling-views
        class entirely: one -shm universe per process, no orphan churn
        between a dialog loop and the ambient loop. Thread-safe (the
        RLock serializes statements; check_same_thread=False).

        Storage(path) stays per-instance for tests and one-shot tools.
        """
        key = str(Path(path).expanduser().resolve())
        instance = cls._shared.get(key)
        if instance is None or instance._closed:
            instance = cls(key)
            cls._shared[key] = instance
        return instance

    @staticmethod
    def recover_all() -> int:
        """Rebuild every live Storage connection in this process.

        In-place recovery of one connection does not stick while its
        siblings keep their own orphan-mapped views of the -wal/-shm;
        the wedge clears only when the whole process re-attaches to the
        real files. Returns the number of instances rebuilt."""
        import weakref as _weakref

        rebuilt = 0
        for registry in list(_live_storages.values()):
            for instance in list(registry):
                try:
                    instance.recover()
                    rebuilt += 1
                except sqlite3.Error:
                    continue
        return rebuilt

    def context_state(self, session_id: str) -> dict:
        """The persisted compression counters; {} when absent or broken."""
        with self._lock:
            row = self._conn.execute(
                "SELECT context_state FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if not row or not row["context_state"]:
            return {}
        try:
            data = json.loads(row["context_state"])
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _rebuild_fts_if_needed(self) -> None:
        """One-time index build for databases created before search existed.

        `COUNT(*)` on an external-content FTS5 table mirrors the content
        table, so row counts cannot detect an empty index. The migration
        is stamped with `PRAGMA user_version` instead. The built-in FTS5
        'rebuild' command reindexes directly — a manual INSERT would also
        fire the sync trigger and corrupt the index.
        """
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 2:
            return
        self._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        self._conn.execute("PRAGMA user_version = 2")
        self._conn.commit()

    # ------------------------------------------------------------- sessions

    @_locked
    def create_session(
        self, *, mode: str, workdir: str, model: str, provider: str,
        session_id: str | None = None,
    ) -> str:
        """`session_id` (ACP session/new) pins a client-chosen handle so
        the row and the protocol id agree; None → generate one."""
        session_id = session_id or uuid.uuid4().hex
        self._conn.execute(
            "INSERT INTO sessions (id, created_at, mode, workdir, model, provider) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, _now(), mode, workdir, model, provider),
        )
        self._conn.commit()
        return session_id

    @_locked
    def session_exists(self, session_id: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row is not None

    @_locked
    def recent_sessions(self, limit: int = 20, include_archived: bool = False) -> list[dict[str, Any]]:
        """Recent sessions, pinned first — for desktop listings.

        Archived sessions stay out of the list unless asked for.
        """
        where = "" if include_archived else "WHERE archived = 0"
        rows = self._conn.execute(
            f"SELECT id, created_at, mode, workdir, model, title, pinned, archived FROM sessions "
            f"{where} ORDER BY pinned DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {**dict(row), "pinned": bool(row["pinned"]), "archived": bool(row["archived"])}
            for row in rows
        ]

    @_locked
    def rename_session(self, session_id: str, title: str) -> None:
        """Set the owner-facing task title (empty string → default name)."""
        title = title.strip()
        if len(title) > 200:
            title = title[:200]
        if not self.session_exists(session_id):
            raise ValueError(f"Сессия «{session_id}» не найдена")
        self._conn.execute(
            "UPDATE sessions SET title = ? WHERE id = ?", (title, session_id)
        )
        self._conn.commit()

    def backfill_titles(self) -> int:
        """Give untitled sessions their first user question as the title.

        Older sessions predate the auto-naming and showed up in the task
        list as «Сессия xxxxxxxx». Same rules as the live naming hook:
        squashed whitespace, 60 chars, only the first USER message
        (system rows never speak for the owner). Owner renames are
        non-empty titles — untouched. Returns how many were filled."""
        untitled = self._conn.execute(
            "SELECT id FROM sessions WHERE title = '' OR title IS NULL"
        ).fetchall()
        filled = 0
        for row in untitled:
            first = self._conn.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
                "ORDER BY seq LIMIT 1",
                (row["id"],),
            ).fetchone()
            if not first or not (first["content"] or "").strip():
                continue
            title = " ".join(first["content"].split())[:60]
            if not title:
                continue
            self._conn.execute(
                "UPDATE sessions SET title = ? WHERE id = ?", (title, row["id"])
            )
            filled += 1
        if filled:
            self._conn.commit()
        return filled

    @_locked
    def session_title(self, session_id: str) -> str:
        """The current task title ('' when the session has none)."""
        row = self._conn.execute(
            "SELECT title FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return row["title"] if row is not None else ""

    def find_session_by_prefix(self, prefix: str) -> str:
        """The full id of the one session whose id starts with `prefix`
        ('' when none; ValueError when the prefix is ambiguous — the caller
        words the honest error)."""
        rows = self._conn.execute(
            "SELECT id FROM sessions WHERE id LIKE ?", (prefix + "%",)
        ).fetchall()
        if not rows:
            return ""
        if len(rows) > 1:
            raise ValueError(f"несколько сессий начинается на «{prefix}» — уточните идентификатор")
        return rows[0]["id"]

    def session_workdir(self, session_id: str) -> str:
        """The session's working folder ('' when the session has none)."""
        row = self._conn.execute(
            "SELECT workdir FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return row["workdir"] if row is not None else ""

    @_locked
    def set_pinned(self, session_id: str, pinned: bool) -> None:
        if not self.session_exists(session_id):
            raise ValueError(f"Сессия «{session_id}» не найдена")
        self._conn.execute(
            "UPDATE sessions SET pinned = ? WHERE id = ?", (int(pinned), session_id)
        )
        self._conn.commit()

    @_locked
    def set_archived(self, session_id: str, archived: bool) -> None:
        if not self.session_exists(session_id):
            raise ValueError(f"Сессия «{session_id}» не найдена")
        self._conn.execute(
            "UPDATE sessions SET archived = ? WHERE id = ?", (int(archived), session_id)
        )
        self._conn.commit()

    # ------------------------------------------------------------- projects

    @_locked
    def projects(self) -> list[dict[str, Any]]:
        """Named folders the owner works in; pinned first, then oldest."""
        rows = self._conn.execute(
            "SELECT id, name, workdir, pinned, created_at FROM projects "
            "ORDER BY pinned DESC, created_at"
        ).fetchall()
        return [{**dict(row), "pinned": bool(row["pinned"])} for row in rows]

    @_locked
    def add_project(self, name: str, workdir: str) -> dict[str, Any]:
        """One project per folder and per name; returns the created row."""
        name = name.strip()
        workdir = workdir.strip()
        if not name:
            raise ValueError("У проекта должно быть название")
        if not workdir:
            raise ValueError("У проекта должна быть папка")
        for existing in self.projects():
            if existing["workdir"] == workdir:
                raise ValueError(f"Проект «{existing['name']}» уже следит за этой папкой")
            if existing["name"] == name:
                raise ValueError(f"Проект с названием «{name}» уже есть")
        project_id = uuid.uuid4().hex[:8]
        self._conn.execute(
            "INSERT INTO projects (id, name, workdir, created_at) VALUES (?, ?, ?, ?)",
            (project_id, name, workdir, _now()),
        )
        self._conn.commit()
        return {"id": project_id, "name": name, "workdir": workdir, "created_at": _now()}

    @_locked
    def rename_project(self, project_id: str, name: str, workdir: str) -> None:
        """Change the project's name and/or folder (dupes ignore itself)."""
        name = name.strip()
        workdir = workdir.strip()
        if not name:
            raise ValueError("У проекта должно быть название")
        if not workdir:
            raise ValueError("У проекта должна быть папка")
        for existing in self.projects():
            if existing["id"] == project_id:
                continue
            if existing["workdir"] == workdir:
                raise ValueError(f"Проект «{existing['name']}» уже следит за этой папкой")
            if existing["name"] == name:
                raise ValueError(f"Проект с названием «{name}» уже есть")
        cursor = self._conn.execute(
            "UPDATE projects SET name = ?, workdir = ? WHERE id = ?",
            (name, workdir, project_id),
        )
        self._conn.commit()
        if cursor.rowcount == 0:
            raise ValueError(f"Проект «{project_id}» не найден")

    @_locked
    def set_project_pinned(self, project_id: str, pinned: bool) -> None:
        cursor = self._conn.execute(
            "UPDATE projects SET pinned = ? WHERE id = ?", (int(pinned), project_id)
        )
        self._conn.commit()
        if cursor.rowcount == 0:
            raise ValueError(f"Проект «{project_id}» не найден")

    @_locked
    def remove_project(self, project_id: str) -> None:
        """Delete a project grouping; the sessions themselves stay."""
        self._conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        self._conn.commit()

    # ------------------------------------------------------------- messages

    @_locked
    def add_message(self, session_id: str, message: ChatMessage) -> int:
        # A new message un-archives the session: hiding is a display
        # filter for idle dialogs, not a preservation mark.
        self._conn.execute(
            "UPDATE sessions SET archived = 0 WHERE id = ? AND archived = 1", (session_id,)
        )
        if self.redactor is not None and message.content:
            message = message.model_copy(update={"content": self.redactor.redact_text(message.content)})
        try:
            return self._add_message_row(session_id, message)
        except sqlite3.DatabaseError as exc:
            # The FTS sync triggers fire on message inserts — a damaged
            # index surfaces as a write failure ("malformed" does not
            # always name fts) even though the transcripts are intact.
            # Rebuild once and retry; real corruption outside the index
            # still propagates to the spill path.
            if classify_db_error(exc) in ("fts", "corrupt") and self.rebuild_fts_index():
                return self._add_message_row(session_id, message)
            raise

    def _add_message_row(self, session_id: str, message: ChatMessage) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS top FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        seq = row["top"] + 1
        tool_calls = (
            json.dumps(
                [call.model_dump() for call in message.tool_calls], ensure_ascii=False
            )
            if message.tool_calls
            else None
        )
        images = (
            json.dumps([image.model_dump() for image in message.images], ensure_ascii=False)
            if message.images
            else None
        )
        cursor = self._conn.execute(
            "INSERT INTO messages (session_id, seq, role, content, tool_calls, tool_call_id, images, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, seq, message.role, message.content, tool_calls, message.tool_call_id, images, _now()),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    @_locked
    def get_messages(
        self,
        session_id: str,
        *,
        before_seq: int | None = None,
        limit: int | None = None,
    ) -> list[ChatMessage]:
        """Messages in chronological order.

        `before_seq` + `limit` page BACKWARDS from a point (the history
        window's «показать раньше»): the newest `limit` rows strictly
        below the anchor, oldest last. Without them — the whole session,
        as before.
        """
        sql = (
            "SELECT seq, role, content, tool_calls, tool_call_id, images FROM messages "
            "WHERE session_id = ?"
        )
        params: list[object] = [session_id]
        if before_seq is not None:
            sql += " AND seq < ?"
            params.append(before_seq)
        sql += " ORDER BY seq DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        rows.reverse()  # chronological again
        messages: list[ChatMessage] = []
        for row in rows:
            tool_calls = None
            if row["tool_calls"]:
                from reeve.providers.base import ToolCallData

                tool_calls = [ToolCallData.model_validate(item) for item in json.loads(row["tool_calls"])]
            images = None
            if row["images"]:
                from reeve.providers.base import ImagePart

                images = [ImagePart.model_validate(item) for item in json.loads(row["images"])]
            messages.append(
                ChatMessage(
                    role=row["role"],
                    content=row["content"],
                    tool_calls=tool_calls,
                    tool_call_id=row["tool_call_id"],
                    images=images,
                    seq=int(row["seq"]),
                )
            )
        return messages

    @_locked
    def last_seq(self, session_id: str) -> int:
        """Storage order of the newest message (0 for an empty session)."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS top FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["top"])

    @_locked
    def fork_session(self, source_id: str, *, upto_seq: int | None = None) -> str:
        """Copy a session prefix into a brand-new session; return its id.

        Messages with seq <= upto_seq (default: all) are copied as they are;
        the new session inherits workdir/model/provider and the `fork` mode.
        A session branch lets the owner continue from any past answer.
        """
        row = self._conn.execute(
            "SELECT workdir, model, provider, title FROM sessions WHERE id = ?", (source_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Сессия «{source_id}» не найдена")
        top = self.last_seq(source_id)
        if upto_seq is None:
            upto_seq = top
        if upto_seq > top:
            raise ValueError(f"Сообщение {upto_seq} не существует в сессии «{source_id}»")
        new_id = uuid.uuid4().hex
        self._conn.execute(
            "INSERT INTO sessions (id, created_at, mode, workdir, model, provider, title) "
            "VALUES (?, ?, 'fork', ?, ?, ?, ?)",
            (new_id, _now(), row["workdir"], row["model"], row["provider"], row["title"]),
        )
        self._conn.execute(
            "INSERT INTO messages (session_id, seq, role, content, tool_calls, tool_call_id, created_at) "
            "SELECT ?, seq, role, content, tool_calls, tool_call_id, created_at "
            "FROM messages WHERE session_id = ? AND seq <= ?",
            (new_id, source_id, upto_seq),
        )
        self._conn.commit()
        return new_id

    # ---------------------------------------------------------- tool events

    @_locked
    def add_tool_event(self, session_id: str, event: ToolEventRecord) -> None:
        if self.redactor is not None:
            result = self.redactor.redact_text(event.result or "")
            args = {key: self.redactor.redact_text(str(value)) if isinstance(value, str) else value for key, value in event.arguments.items()}
            event = ToolEventRecord(
                tool_name=event.tool_name,
                arguments=args,
                result=result,
                status=event.status,
                duration_ms=event.duration_ms,
                output_bytes=event.output_bytes,
                action_class=event.action_class,
            )
        self._conn.execute(
            "INSERT INTO tool_events (session_id, tool_name, arguments, result, status, created_at, "
            "duration_ms, output_bytes, action_class) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                event.tool_name,
                json.dumps(event.arguments, ensure_ascii=False),
                event.result,
                event.status,
                _now(),
                event.duration_ms,
                event.output_bytes,
                event.action_class,
            ),
        )
        self._conn.commit()

    @_locked
    def get_tool_events(self, session_id: str) -> list[ToolEventRecord]:
        rows = self._conn.execute(
            "SELECT tool_name, arguments, result, status, duration_ms, output_bytes, action_class "
            "FROM tool_events WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
        return [
            ToolEventRecord(
                tool_name=row["tool_name"],
                arguments=json.loads(row["arguments"]),
                result=row["result"],
                status=row["status"],
                duration_ms=row["duration_ms"],
                output_bytes=row["output_bytes"],
                action_class=row["action_class"],
            )
            for row in rows
        ]

    # ---------------------------------------------------------------- turns

    # Tables the incremental cloud collector may read by rowid; anything
    # else is refused (this method builds SQL from a caller-supplied name).
    _SYNC_TABLES = frozenset({"sessions", "messages", "tool_events", "turns"})

    def rows_since(self, table: str, after_rowid: int, limit: int = 5000) -> list[dict[str, Any]]:
        """Rows of a sync-table with rowid > after_rowid, oldest first.

        Read-only and cursor-friendly: the cloud sync collector moves a
        per-table cursor to the last collected rowid, so the next pass
        re-reads nothing. Unknown tables raise ValueError (allowlist, not
        string interpolation)."""
        if table not in self._SYNC_TABLES:
            raise ValueError(f"table not allowed for incremental reads: {table!r}")
        rows = self._conn.execute(
            f"SELECT rowid AS rowid, * FROM {table} WHERE rowid > ? ORDER BY rowid LIMIT ?",
            (int(after_rowid), int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def add_turn(self, session_id: str, turn: TurnRecord) -> None:
        self._conn.execute(
            "INSERT INTO turns (session_id, input_tokens, output_tokens, total_tokens, "
            "api_calls, completed, exit_reason, seconds, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                turn.input_tokens,
                turn.output_tokens,
                turn.total_tokens,
                turn.api_calls,
                int(turn.completed),
                turn.exit_reason,
                turn.seconds,
                _now(),
            ),
        )
        self._conn.commit()

    @_locked
    def session_usage(self, session_id: str) -> dict[str, int]:
        """Total usage across the session — for showing to the owner."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(input_tokens), 0) AS inp, "
            "COALESCE(SUM(output_tokens), 0) AS outp, "
            "COALESCE(SUM(total_tokens), 0) AS total, "
            "COALESCE(SUM(api_calls), 0) AS calls "
            "FROM turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return {
            "input_tokens": row["inp"],
            "output_tokens": row["outp"],
            "total_tokens": row["total"],
            "api_calls": row["calls"],
        }

    @_locked
    def search_sessions(self, query: str, limit: int = 20) -> list[SearchResult]:
        """Full-text search over all past messages (FTS5, no LLM involved).

        FTS-scoped corruption heals itself: a damaged index is rebuilt
        once and the query retried — the transcripts were never lost.
        """
        if not self._fts_available:
            raise SearchError("FTS5 недоступен в этой сборке SQLite — поиск по сессиям невозможен")
        match_query = _sanitize_fts_query(query)
        if not match_query:
            return []
        try:
            rows = self._conn.execute(
                "SELECT messages.session_id AS session_id, messages.created_at AS created_at, "
                "messages.role AS role, messages.content AS content, messages.seq AS seq, "
                "snippet(messages_fts, 0, '»', '«', '…', 12) AS snippet "
                "FROM messages_fts JOIN messages ON messages.id = messages_fts.rowid "
                "WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                (match_query, limit),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            if classify_db_error(exc) != "fts" or not self.rebuild_fts_index():
                raise
            rows = self._conn.execute(
                "SELECT messages.session_id AS session_id, messages.created_at AS created_at, "
                "messages.role AS role, messages.content AS content, messages.seq AS seq, "
                "snippet(messages_fts, 0, '»', '«', '…', 12) AS snippet "
                "FROM messages_fts JOIN messages ON messages.id = messages_fts.rowid "
                "WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                (match_query, limit),
            ).fetchall()
        return [
            SearchResult(
                session_id=row["session_id"],
                created_at=row["created_at"],
                role=row["role"],
                seq=int(row["seq"]),
                snippet=row["snippet"],
                content=row["content"] or "",
            )
            for row in rows
        ]

    def rebuild_fts_index(self) -> bool:
        """Rebuild the FTS index ('rebuild' command reindexes directly).

        True when the index was rebuilt — the transcripts were never
        lost, only the search mirror was damaged.
        """
        try:
            self._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            self._conn.commit()
            return True
        except sqlite3.DatabaseError:
            return False

    # ------------------------------------------------------------ retention

    @_locked
    def prune_sessions(
        self,
        *,
        older_than_days: int = 0,
        keep: int = 0,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Delete old sessions the owner has not pinned; return the counts.

        Candidates: non-pinned sessions older than `older_than_days`
        (0 = age is not a filter). `keep` spares that many newest
        candidates (0 = clean everything eligible). Pinned sessions are
        never touched; archived ones are deletable like any other old
        data (archiving is a display filter, not a preservation mark).
        With dry_run nothing is deleted — the same counts come back
        as they *would* be deleted.
        """
        if older_than_days <= 0 and keep <= 0:
            raise ValueError("Укажите хотя бы один фильтр: older_than_days или keep")
        cutoff = ""
        if older_than_days > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(
                timespec="seconds"
            )
        rows = self._conn.execute(
            "SELECT id FROM sessions WHERE pinned = 0 "
            + ("AND created_at < ? " if cutoff else "")
            + "ORDER BY created_at DESC",
            (cutoff,) if cutoff else (),
        ).fetchall()
        doomed = [row["id"] for row in rows]
        if keep > 0:
            # The newest `keep` candidates survive regardless of age.
            doomed = doomed[keep:]
        counts = {"sessions": len(doomed), "messages": 0, "tool_events": 0, "turns": 0}
        if not doomed or dry_run:
            return counts
        placeholders = ",".join("?" * len(doomed))
        for table in ("messages", "tool_events", "turns"):
            cursor = self._conn.execute(
                f"DELETE FROM {table} WHERE session_id IN ({placeholders})", doomed
            )
            counts[table] = cursor.rowcount
        cursor = self._conn.execute(f"DELETE FROM sessions WHERE id IN ({placeholders})", doomed)
        counts["sessions"] = cursor.rowcount
        self._conn.commit()
        return counts

    @_locked
    def auto_archive_idle(self, *, idle_days: int = 3) -> int:
        """Archive sessions idle for `idle_days` (pinned excluded).

        Archiving is a soft hide: nothing is deleted, and resuming a
        session un-archives it in the UI. Keeps the working set small
        without destructive effects.
        """
        if idle_days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=idle_days)).isoformat(
            timespec="seconds"
        )
        cursor = self._conn.execute(
            """
            UPDATE sessions SET archived = 1
            WHERE archived = 0 AND pinned = 0
              AND COALESCE(
                    (SELECT MAX(m.created_at) FROM messages m
                      WHERE m.session_id = sessions.id),
                    created_at
                  ) < ?
            """,
            (cutoff,),
        )
        self._conn.commit()
        return int(cursor.rowcount or 0)

    def store_lock_available(self, *, timeout_ms: int = 250) -> bool:
        """Can this process take a write lock right now?

        A VACUUM retires the store generation other writers hold — automatic
        maintenance must skip while someone else is writing. A short
        BEGIN IMMEDIATE attempt is the portable probe.
        """
        try:
            self._conn.execute("PRAGMA busy_timeout = %d" % timeout_ms)
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("ROLLBACK")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            try:
                self._conn.execute("PRAGMA busy_timeout = 5000")
            except sqlite3.OperationalError:
                pass

    @_locked
    def vacuum_if_bloated(
        self,
        *,
        free_ratio: float = 0.25,
        freed_rows: int = 0,
        min_interval_days: float = 30.0,
        last_vacuum: str = "",
        require_lock: bool = True,
    ) -> bool:
        """Compact the file when the maintenance preconditions hold.

        All four gates from the bigger engine's housekeeping: the prune
        pass actually freed rows this hour, ≥ `min_interval_days` since
        the last VACUUM, a quarter of the file is free pages, and no
        other process holds the store. Returns whether VACUUM ran.
        """
        if freed_rows <= 0:
            return False  # nothing was reclaimed — compacting buys nothing
        if last_vacuum:
            try:
                previous = datetime.fromisoformat(last_vacuum)
                if datetime.now(timezone.utc) - previous < timedelta(days=min_interval_days):
                    return False
            except ValueError:
                pass  # a broken stamp never blocks maintenance
        row = self._conn.execute("PRAGMA freelist_count").fetchone()
        free = int(row[0])
        row = self._conn.execute("PRAGMA page_count").fetchone()
        total = int(row[0])
        if total == 0 or free / total < free_ratio:
            return False
        if require_lock and not self.store_lock_available():
            return False  # a concurrent writer — skip, never wedge sessions
        self._conn.execute("VACUUM")
        return True

    def _post_connect(self) -> None:
        """Everything every connection needs after (re)opening: WAL mode,
        the WAL size cap, the FTS schema, and the column migrations —
        a recovered connection may land on an OLDER-schema file (a
        restored backup), and without the migrations its writes would
        fail on missing columns forever."""
        # WAL mode is verified in _open_connection_raw; here only the
        # concurrency knobs.
        self._conn.execute("PRAGMA busy_timeout = 5000")
        # Cap the WAL high-water mark: without it the -wal file keeps the
        # size of the largest transaction ever and never returns disk.
        self._conn.execute("PRAGMA journal_size_limit = 67108864")  # 64 MiB
        self._fts_available = fts5_available()
        if self._fts_available:
            self._conn.executescript(_SCHEMA_FTS)
            self._rebuild_fts_if_needed()
        self._migrate_sessions_v3()
        self._migrate_messages_v6()

    def _reconnect(self) -> None:
        """Rebuild the raw connection in place (schema is IF NOT EXISTS-safe;
        stamps/migrations already applied — nothing to redo).

        If the reopen still fails with IOERR, a stale `-shm` (coordination
        state left by a checkpointing side process) is removed — but only
        when no sibling connection of this process is alive on the same
        path; the `-wal` is never touched here.
        """
        # The old connection closes under side-file protection: its
        # stale -shm view would otherwise misjudge "last connection" and
        # unlink the fresh side files the rebuild is about to create.
        self._close_protected(self._conn)
        try:
            self._conn = _open_connection_raw(self._path, allow_shm_drop=_shm_removal_safe(self._path, exclude=self))
        except sqlite3.OperationalError:
            if _shm_removal_safe(self._path, exclude=self):
                # IOERR again and we are alone: drop the stale -shm, retry once.
                Path(str(self._path) + "-shm").unlink(missing_ok=True)
                self._conn = _open_connection_raw(self._path, allow_shm_drop=False)
            else:
                # Siblings alive — removal would poison them. Give the file
                # a beat to settle (the sibling's own heal may be mid-flight)
                # and re-open plainly.
                time.sleep(0.05)
                self._conn = _open_connection_raw(self._path, allow_shm_drop=False)
        self._post_connect()

    @_locked
    def close(self) -> None:
        """Mark closed, discard from the registry, and close the raw
        connection under the side-file protection (sqlite's close-time
        -wal/-shm unlink is defused by the rename dance)."""
        self._closed = True
        registry = _live_storages.get(str(self._path))
        if registry is not None:
            registry.discard(self)
        self._close_protected(self._conn)
        # No live instances of this path left in the process: the anchor
        # has nobody to protect — close it too (fd hygiene; without this
        # the anchors accumulate past FD_SETSIZE and break select()).
        if registry is not None and not registry:
            old_anchor = _anchors.pop(str(self._path), None)
            if old_anchor is not None:
                self._close_protected(old_anchor)
            _live_storages.pop(str(self._path), None)


def _open_connection_raw(path: Path, allow_shm_drop: bool = True) -> sqlite3.Connection:
    """Raw connect + schema; NOTADB/garbage raises StorageDamaged with
    guided recovery text instead of a raw traceback.

    On IOERR **or a transient "malformed" at open** (a stale `-shm`
    WAL-index makes a fresh reader misread the file — seen live: the same
    path passes `quick_check` seconds later) the `-shm` is removed and
    the connect retried once — the `-wal` is never touched here.
    `allow_shm_drop=False` (sibling connections alive) retries plainly:
    unlinking under live siblings poisons their mappings."""
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        # VERIFY the WAL mode actually engaged: with a stale -shm/-wal
        # pair the pragma silently returns "delete" and the connection
        # runs in rollback-journal mode with orphaned side-file views —
        # the silent-loss shape seen live. Nuke the stale pair and
        # reattach (no healthy WAL connection can exist alongside it).
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            # Checkpoint-first: try to push the -wal frames into the main
            # file before nuking the pair - saves the last transactions
            # when the -wal content itself is readable.
            try:
                chk = sqlite3.connect(path, check_same_thread=False)
                chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                chk.close()
            except sqlite3.Error:
                pass  # unreadable - nothing to save
            Path(str(path) + "-wal").unlink(missing_ok=True)
            Path(str(path) + "-shm").unlink(missing_ok=True)
            conn.close()
            conn = sqlite3.connect(path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA)
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise StorageDamaged(
                    f"{path} не переключается в WAL-режим ({mode}) — "
                    "перенесите файл в сторону и начните заново."
                )
    except sqlite3.DatabaseError as exc:
        text = str(exc).lower()
        if "disk i/o error" in text or "malformed" in text:
            shm = Path(str(path) + "-shm")
            if not allow_shm_drop:
                # Siblings alive: their own _locked heal may clear the stale
                # state — give it a short window before escalating.
                for _ in range(5):
                    time.sleep(0.1)
                    conn.close()
                    conn = sqlite3.connect(path, check_same_thread=False)
                    conn.row_factory = sqlite3.Row
                    try:
                        conn.executescript(_SCHEMA)
                        return conn
                    except sqlite3.DatabaseError:
                        continue
                # Still broken after the settle window: every connection on
                # this path is reading through the same stale -shm — the
                # removal IS the cure now, not a poison.
            shm.unlink(missing_ok=True)
            conn.close()
            conn2 = sqlite3.connect(path, check_same_thread=False)
            conn2.row_factory = sqlite3.Row
            try:
                conn2.executescript(_SCHEMA)
                return conn2
            except sqlite3.DatabaseError as db_exc:
                raise StorageDamaged(
                    f"{path} не является базой SQLite ({db_exc}). "
                    "Восстановите из последнего бэкапа (reeve backup) или "
                    "перенесите файл в сторону и начните заново."
                ) from db_exc
        raise StorageDamaged(
            f"{path} не является базой SQLite ({exc}). "
            "Восстановите из последнего бэкапа (reeve backup) или "
            "перенесите файл в сторону и начните заново."
        ) from exc
    return conn


def usage_to_dict(usage: Usage) -> dict[str, Any]:
    """Token usage as report fields (stable validation-report format)."""
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
        "total_tokens": usage.total_tokens,
    }
