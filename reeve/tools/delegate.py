"""The `delegate_task` tool: a fresh-context subagent for one bounded task.

The in-process MVP of a bigger engine's delegation: the child is a
brand-new agent loop built by the same runtime — unattended guard
(SCHEDULED), the parent's effective tool list minus `delegate_task`
itself (depth 1, no recursion), its own iteration budget. The parent
sees only the child's final text; the child's token usage folds into
the parent's turn through a shared sink, so the per-turn report stays
complete. Available only where an owner could make use of delegation
(chat/server/telegram); scheduled jobs spend tokens on themselves.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.tools.registry import Tool, json_object_schema

MAX_DELEGATED_TEXT_CHARS = 4000


def build_delegate_task_tool(
    settings: Any,
    *,
    child_enabled: list[str],
    record: Any,
) -> Tool:
    """A tool bound to one parent context.

    `child_enabled` is the parent's effective list minus `delegate_task`;
    `record(usage, api_calls)` is the loop's sink for token accounting.
    """

    def run(args: dict[str, Any], workdir: Path) -> str:
        from reeve.core.loop import (
            EXIT_FINAL_TEXT,
            EXIT_ITERATIONS_LIMIT,
            EXIT_PROVIDER_ERROR,
        )
        from reeve.runtime import build_loop  # local import: runtime builds this tool

        task = str(args.get("task", "")).strip()
        if not task:
            return "Ошибка: пустая задача — сформулируйте, что именно сделать."
        raw_workdir = str(args.get("workdir", "")).strip()
        target = Path(raw_workdir).expanduser().resolve() if raw_workdir else workdir
        from reeve.approval import Mode

        child = build_loop(
            settings,
            Mode.SCHEDULED,
            workdir=target,
            platform="scheduled",
            _enabled_override=child_enabled,
        )
        try:
            result = child.run(task)
        finally:
            storage = getattr(child, "_storage", None)
            if storage is not None:
                try:
                    storage.close()
                except Exception:  # noqa: BLE001 — closing must never break the turn
                    pass
        record(result.usage, result.api_calls)
        if result.exit_reason == EXIT_FINAL_TEXT:
            text = result.final_text.strip() or "(подзадача вернула пустой ответ)"
            if len(text) > MAX_DELEGATED_TEXT_CHARS:
                text = text[:MAX_DELEGATED_TEXT_CHARS] + "…(обрезано — детали в сессии подзадачи)"
            session_note = f" (сессия подзадачи: {result.session_id[:8]})" if result.session_id else ""
            return f"Подзадача выполнена{session_note}:\n\n{text}"
        honest = {
            EXIT_ITERATIONS_LIMIT: "упёрлась в лимит итераций",
            EXIT_PROVIDER_ERROR: f"ошибка провайдера: {result.error}",
        }.get(result.exit_reason, f"не завершена: {result.exit_reason}")
        return (
            f"Подзадача {honest}. Верните владельцу честный итог: что сделано до сбоя "
            "и чего не хватает, — либо повторите с более узкой задачей."
        )

    return Tool(
        name="delegate_task",
        description=(
            "Поручить подзадачу свежему агенту с чистым контекстом (без этой "
            "истории диалога): task — самодостаточная задача, workdir — необязательная "
            "рабочая папка (по умолчанию ваша). Подзадача исполняется в безлюдном "
            "режиме: опасные действия запрещены, переспросить некого. Вложенный "
            "делегат запрещён (глубина 1). Расходует токены — каждый ход ребёнка "
            "прибавляется к вашему отчёту. Полезно для объёмной рутины: перечитать "
            "много файлов, собрать сводку, — не замусоривая основной диалог."
        ),
        parameters=json_object_schema(
            {
                "task": {"type": "string", "description": "Самодостаточная задача для подагента"},
                "workdir": {
                    "type": "string",
                    "description": "Рабочая папка подагенты (по умолчанию — текущая)",
                },
            },
            ["task"],
        ),
        # Free: the child runs behind the unattended guard by construction,
        # and it has strictly fewer tools than the parent (no recursion).
        approval=lambda args, workdir: None,
        run=run,
    )
