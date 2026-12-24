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
            lines.append(f"- [{hit.session_id[:8]} #{hit.seq}] {hit.created_at[:16]} {hit.role}: {snippet}")
        lines.append(
            "Продолжить сессию нельзя из инструмента, но содержание можно "
            "посмотреть через session_read(session_id) — целиком (окно вокруг "
            "находки: around_seq = число после [id#] в находке)."
        )
        return "\n".join(lines)

    def read_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        session_id = str(args["session_id"]).strip()
        if not storage.session_exists(session_id):
            return f"Ошибка: сессия «{session_id[:8]}» не найдена."
        messages = storage.get_messages(session_id)
        all_rows = [m for m in messages if m.role != "system"]
        limit = min(max(int(args.get("limit", 20)), 1), MAX_READ_MESSAGES)
        around_seq = args.get("around_seq")
        if around_seq is not None:
            # Scroll to a hit found by session_search: a window centered
            # on that position instead of the session's tail.
            try:
                target = int(around_seq)
            except (TypeError, ValueError):
                return "Ошибка: around_seq должен быть номером сообщения (seq из session_search)."
            index = next((i for i, m in enumerate(all_rows) if getattr(m, "seq", i + 1) == target), None)
            if index is None:
                return f"Ошибка: в сессии {session_id[:8]} нет сообщения с seq={target}."
            half = max(1, limit // 2)
            selected = all_rows[max(0, index - half): index - half + limit]
            first_seq = getattr(selected[0], "seq", target)
            lines = [f"Окно вокруг seq={target} (с {first_seq}) сессии {session_id[:8]}:"]
        else:
            selected = all_rows[-limit:]
            if not selected:
                return "Сессия найдена, но сообщений в ней нет."
            lines = [f"Последние {len(selected)} из {len(all_rows)} сообщений сессии {session_id[:8]}:"]
        for message in selected:
            seq_label = f" (seq={message.seq})" if hasattr(message, "seq") else ""
            content = message.content or "(инструмент)"
            if len(content) > MAX_MESSAGE_CHARS:
                content = content[:MAX_MESSAGE_CHARS] + "…(обрезано)"
            lines.append(f"--- {message.role}{seq_label} ---\n{content}")
        return "\n".join(lines)

    search = Tool(
        name="session_search",
        description=(
            "Полнотекстовый поиск по всем прошлым диалогам (без сетевого "
            "поиска, по локальной базе). Ищите точные слова — морфологии нет: "
            "«касса» не найдёт «кассе». Синтаксис: несколько слов — все должны "
            "встретиться (AND); «в кавычках» — точная фраза; OR — любое из слов; "
            "NOT — исключить слово; префикс* — по началу слова; скобки для групп. "
            'Пример: "план на неделю" AND (отчёт OR встреча) NOT 2025.'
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
            "Прочитать сообщения одной прошлой сессии по её id (id приходит "
            "из session_search или от владельца): последние limit сообщений "
            "или окно вокруг найденного места (around_seq — seq из находки)."
        ),
        parameters=json_object_schema(
            {
                "session_id": {"type": "string", "description": "Идентификатор сессии"},
                "limit": {"type": "integer", "description": "Сколько сообщений, по умолчанию 20"},
                "around_seq": {"type": "integer", "description": "Показать окно вокруг этого seq вместо хвоста"},
            },
            ["session_id"],
        ),
        approval=lambda args, workdir: None,
        run=read_run,
    )
    return search, read
