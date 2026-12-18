"""Reeve storage: SQLite (stdlib sqlite3).

Sessions, messages (role/content/tool calls), tool events and per-turn
token usage. The data stays on the owner's machine; only the request to
the chosen model leaves it.
"""

from __future__ import annotations

import json
import sqlite3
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
    provider   TEXT NOT NULL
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


class Storage:
    """Local SQLite database; opens eagerly and creates the schema itself."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.execute("PRAGMA journal_mode=WAL")

    # ------------------------------------------------------------- sessions

    def create_session(self, *, mode: str, workdir: str, model: str, provider: str) -> str:
        session_id = uuid.uuid4().hex
        self._conn.execute(
            "INSERT INTO sessions (id, created_at, mode, workdir, model, provider) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, _now(), mode, workdir, model, provider),
        )
        self._conn.commit()
        return session_id

    def session_exists(self, session_id: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row is not None

    # ------------------------------------------------------------- messages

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

    def get_messages(self, session_id: str) -> list[ChatMessage]:
        rows = self._conn.execute(
            "SELECT role, content, tool_calls, tool_call_id FROM messages "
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
                )
            )
        return messages

    # ---------------------------------------------------------- tool events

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
