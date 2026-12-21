"""Cross-session recall as model tools: full-text search + session reading.

The same SQLite the loop already writes to; both tools are read-only, so
the guard leaves them free. Search raises SearchError when FTS5 is not
available — the registry turns that into an error text for the model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.storage import Storage
from reeve.tools.registry import Tool, json_object_schema

MAX_SNIPPETS = 20
MAX_READ_MESSAGES = 30
MAX_MESSAGE_CHARS = 1500


def build_session_tools(storage: Storage) -> tuple[Tool, Tool]:
    """`session_search` and `session_read` bound to the loop's storage."""

    def search_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        query = str(args["query"]).strip()
        if not query:
            return "Ошибка: пустой запрос."
        limit = min(max(int(args.get("limit", 10)), 1), MAX_SNIPPETS)
        try:
            hits = storage.search_sessions(query, limit=limit)
        except Exception as exc:  # noqa: BLE001 — FTS5 missing etc. becomes text
            return f"Ошибка поиска: {exc}"
        if not hits:
            return f"По прошлым сессиям совпадений нет: «{query}»."
        lines = [f"Найдено {len(hits)}:"]
        for hit in hits:
            snippet = hit.snippet.replace("\n", " ").strip()
            lines.append(f"- [{hit.session_id[:8]}] {hit.created_at[:16]} {hit.role}: {snippet}")
        lines.append(
            "Продолжить сессию нельзя из инструмента, но содержание можно "
            "посмотреть через session_read(session_id)."
        )
        return "\n".join(lines)

    def read_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        session_id = str(args["session_id"]).strip()
        if not storage.session_exists(session_id):
            return f"Ошибка: сессия «{session_id[:8]}» не найдена."
        messages = storage.get_messages(session_id)
        messages = [m for m in messages if m.role != "system"]
        limit = min(max(int(args.get("limit", 20)), 1), MAX_READ_MESSAGES)
        selected = messages[-limit:]
        if not selected:
            return "Сессия найдена, но сообщений в ней нет."
        lines = [f"Последние {len(selected)} из {len(messages)} сообщений сессии {session_id[:8]}:"]
        for message in selected:
            content = message.content or "(инструмент)"
            if len(content) > MAX_MESSAGE_CHARS:
                content = content[:MAX_MESSAGE_CHARS] + "…(обрезано)"
            lines.append(f"--- {message.role} ---\n{content}")
        return "\n".join(lines)

    search = Tool(
        name="session_search",
        description=(
            "Полнотекстовый поиск по всем прошлым диалогам (без сетевого "
            "поиска, по локальной базе). Ищите точные слова — морфологии нет: "
            "«касса» не найдёт «кассе». Синтаксис: несколько слов — все должны "
            "встретиться (AND); «в кавычках» — точная фраза; OR — любое из слов; "
            "NOT — исключить слово; префикс* — по началу слова; скобки для групп. "
            'Пример: "налоговый календарь" AND (взнос OR страховые) NOT 2025.'
        ),
        parameters=json_object_schema(
            {
                "query": {"type": "string", "description": "Что искать (поддерживает AND/OR/NOT, \"фразы\", префикс*, скобки)"},
                "limit": {"type": "integer", "description": "Максимум находок, по умолчанию 10"},
            },
            ["query"],
        ),
        approval=lambda args, workdir: None,
        run=search_run,
    )
    read = Tool(
        name="session_read",
        description=(
            "Прочитать последние сообщения одной прошлой сессии по её id "
            "(id приходит из session_search или от владельца)."
        ),
        parameters=json_object_schema(
            {
                "session_id": {"type": "string", "description": "Идентификатор сессии"},
                "limit": {"type": "integer", "description": "Сколько последних сообщений, по умолчанию 20"},
            },
            ["session_id"],
        ),
        approval=lambda args, workdir: None,
        run=read_run,
    )
    return search, read
