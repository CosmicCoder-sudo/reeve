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
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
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
    archived   INTEGER NOT NULL DEFAULT 0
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


@dataclass(frozen=True)
class ToolEventRecord:
    tool_name: str
    arguments: dict[str, Any]
    result: str
    status: str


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


class SearchError(Exception):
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


def _sanitize_fts_query(query: str) -> str:
    """Reduce a user query to safe FTS5 terms: quoted words joined by OR.

    Quotes, hyphens and boolean operators would otherwise be parsed as
    FTS5 syntax and crash the query.
    """
    tokens = _TOKEN_RE.findall(query)
    return " OR ".join(f'"{token}"' for token in tokens)


def _locked(method):
    """Serialize a Storage operation across threads (RLock — reentrant)."""

    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Storage:
    """Local SQLite database; opens eagerly and creates the schema itself.

    The connection is cross-thread (`check_same_thread=False`) and every
    operation is serialized by an internal lock — the local JSON-RPC
    server serves requests from worker threads.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._fts_available = fts5_available()
        if self._fts_available:
            self._conn.executescript(_SCHEMA_FTS)
            self._rebuild_fts_if_needed()
        self._migrate_sessions_v3()

    def _migrate_sessions_v3(self) -> None:
        """Sessions gain title/pinned (v3): add the columns to older databases."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(sessions)")}
        if "title" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
        if "pinned" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        if "archived" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        # Projects created before pinning existed gain the column the same way.
        pcolumns = {row[1] for row in self._conn.execute("PRAGMA table_info(projects)")}
        if "pinned" not in pcolumns:
            self._conn.execute("ALTER TABLE projects ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 3:
            self._conn.execute("PRAGMA user_version = 3")
        self._conn.commit()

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
    def create_session(self, *, mode: str, workdir: str, model: str, provider: str) -> str:
        session_id = uuid.uuid4().hex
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

    @_locked
    def session_title(self, session_id: str) -> str:
        """The current task title ('' when the session has none)."""
        row = self._conn.execute(
            "SELECT title FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return row["title"] if row is not None else ""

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
        cursor = self._conn.execute(
            "INSERT INTO messages (session_id, seq, role, content, tool_calls, tool_call_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_id, seq, message.role, message.content, tool_calls, message.tool_call_id, _now()),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    @_locked
    def get_messages(self, session_id: str) -> list[ChatMessage]:
        rows = self._conn.execute(
            "SELECT seq, role, content, tool_calls, tool_call_id FROM messages "
            "WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
        messages: list[ChatMessage] = []
        for row in rows:
            tool_calls = None
            if row["tool_calls"]:
                from reeve.providers.base import ToolCallData

                tool_calls = [ToolCallData.model_validate(item) for item in json.loads(row["tool_calls"])]
            messages.append(
                ChatMessage(
                    role=row["role"],
                    content=row["content"],
                    tool_calls=tool_calls,
                    tool_call_id=row["tool_call_id"],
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
        self._conn.execute(
            "INSERT INTO tool_events (session_id, tool_name, arguments, result, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                event.tool_name,
                json.dumps(event.arguments, ensure_ascii=False),
                event.result,
                event.status,
                _now(),
            ),
        )
        self._conn.commit()

    @_locked
    def get_tool_events(self, session_id: str) -> list[ToolEventRecord]:
        rows = self._conn.execute(
            "SELECT tool_name, arguments, result, status FROM tool_events "
            "WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
        return [
            ToolEventRecord(
                tool_name=row["tool_name"],
                arguments=json.loads(row["arguments"]),
                result=row["result"],
                status=row["status"],
            )
            for row in rows
        ]

    # ---------------------------------------------------------------- turns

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
        """Full-text search over all past messages (FTS5, no LLM involved)."""
        if not self._fts_available:
            raise SearchError("FTS5 недоступен в этой сборке SQLite — поиск по сессиям невозможен")
        match_query = _sanitize_fts_query(query)
        if not match_query:
            return []
        rows = self._conn.execute(
            "SELECT messages.session_id AS session_id, messages.created_at AS created_at, "
            "messages.role AS role, messages.content AS content, "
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
                snippet=row["snippet"],
                content=row["content"] or "",
            )
            for row in rows
        ]

    @_locked
    def close(self) -> None:
        self._conn.close()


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
