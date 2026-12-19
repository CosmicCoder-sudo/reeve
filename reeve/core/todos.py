"""The agent's todo list: a revisioned in-memory plan for the current session.

The list lives on the loop (not in storage) and is re-injected into the
transcript after context compression with a stable marker, so a long task
plan survives squeezing. The monotonic revision lets callers detect stale
writes; a UI can read it through the same object.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.providers.base import ChatMessage
from reeve.tools.registry import Tool, json_object_schema

STATUSES = ("pending", "in_progress", "done")
MAX_ITEMS = 50
MAX_TEXT_CHARS = 500

# Stable marker at the head of the re-injected message.
TODO_MARKER = "[Список задач агента]"


class TodoList:
    """Ordered items with a status each; the revision grows on every write."""

    def __init__(self) -> None:
        self._items: list[dict[str, str]] = []
        self._revision = 0

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def items(self) -> list[dict[str, str]]:
        return [dict(item) for item in self._items]

    def replace(self, raw_items: list[dict[str, Any]]) -> int:
        """Validate and install a new list; returns the new revision.

        Raises ValueError on bad input — the registry turns that into an
        error text for the model.
        """
        if not isinstance(raw_items, list):
            raise ValueError("items должен быть массивом объектов {text, status}.")
        if len(raw_items) > MAX_ITEMS:
            raise ValueError(f"Слишком много пунктов ({len(raw_items)}, лимит {MAX_ITEMS}).")
        items: list[dict[str, str]] = []
        for index, raw in enumerate(raw_items, start=1):
            if not isinstance(raw, dict):
                raise ValueError(f"Пункт {index} — не объект.")
            text = str(raw.get("text", "")).strip()
            status = str(raw.get("status", "pending"))
            if not text:
                raise ValueError(f"Пункт {index}: пустой text.")
            if len(text) > MAX_TEXT_CHARS:
                raise ValueError(f"Пункт {index}: text длиннее {MAX_TEXT_CHARS} символов.")
            if status not in STATUSES:
                raise ValueError(
                    f"Пункт {index}: status={status!r}; допустимо: {', '.join(STATUSES)}."
                )
            items.append({"text": text, "status": status})
        self._items = items
        self._revision += 1
        return self._revision

    def is_empty(self) -> bool:
        return not self._items

    def render(self) -> str:
        """Human/model-readable view with the marker and the revision."""
        if not self._items:
            return f"{TODO_MARKER} пусто (ревизия {self._revision})."
        icons = {"pending": "·", "in_progress": "→", "done": "✓"}
        lines = [f"{TODO_MARKER} ревизия {self._revision}"]
        for index, item in enumerate(self._items, start=1):
            lines.append(f"{index}. [{icons[item['status']]}] {item['text']}")
        return "\n".join(lines)

    def as_message(self) -> ChatMessage:
        """A system-role message carrying the current list (for re-injection)."""
        return ChatMessage(role="system", content=self.render())


def build_todo_tools(todo_list: TodoList) -> tuple[Tool, Tool]:
    """`todo_read` / `todo_write` bound to one TodoList (in-memory, free)."""

    def read_run(args: dict[str, Any], workdir: Path) -> str:
        del args, workdir
        return todo_list.render()

    def write_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        revision = todo_list.replace(args.get("items", []))
        return f"Список задач обновлён (ревизия {revision}).\n{todo_list.render()}"

    read = Tool(
        name="todo_read",
        description="Показать текущий список задач этого диалога и его ревизию.",
        parameters=json_object_schema({}, []),
        approval=lambda args, workdir: None,
        run=read_run,
    )
    write = Tool(
        name="todo_write",
        description=(
            "Заменить список задач этого диалога ЦЕЛИКОМ: массив пунктов "
            "{text, status}, status ∈ pending | in_progress | done. Пишите "
            "список перед многошаговой работой и обновляйте статусы по ходу; "
            "список сохраняется при сжатии контекста."
        ),
        parameters=json_object_schema(
            {
                "items": {
                    "type": "array",
                    "description": "Пункты списка",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string", "description": "Что сделать"},
                            "status": {
                                "type": "string",
                                "enum": list(STATUSES),
                                "description": "pending | in_progress | done",
                            },
                        },
                        "required": ["text", "status"],
                    },
                },
            },
            ["items"],
        ),
        approval=lambda args, workdir: None,
        run=write_run,
    )
    return read, write
