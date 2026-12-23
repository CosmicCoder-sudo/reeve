"""Kanban tools: the model orchestrates cards, dispatched workers close them.

One tool set serves both roles, and the store's CAS decides who is who:
`kanban_complete` / `kanban_block` / `kanban_heartbeat` are bound to the
worker's own run (injected by the dispatcher via REEVE_KANBAN_* env) and
refuse an outsider; `kanban_create` / `kanban_list` / `kanban_show` /
`kanban_unblock` are the orchestrator surface. Creating a card is a free
action class — the card's work happens later in an unattended-guarded
worker, so nothing dangerous slips through scheduling, same as
schedule_job.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.kanban.store import BoardError, KanbanStore, event_lines, worker_context_from_env
from reeve.tools.registry import Tool, json_object_schema


def build_kanban_tools(store: KanbanStore) -> tuple[Tool, ...]:
    """Five tools bound to one board."""

    def create_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        parents_raw = args.get("parents")
        parents = [str(pid).strip() for pid in parents_raw if str(pid).strip()] if isinstance(parents_raw, list) else []
        try:
            task = store.create(
                title=str(args.get("title", "")).strip(),
                body=str(args.get("body", "")).strip(),
                parents=parents,
            )
        except BoardError as exc:
            return f"Ошибка: {exc}"
        if parents:
            return (
                f"Карточка «{task['title']}» создана (id {task['id']}, статус {task['status']}) "
                f"и ждёт родителей: {', '.join(parents)}. Когда все они будут done, карточка "
                "сама поедет к воркеру (recompute_ready при диспетчеризации)."
            )
        return (
            f"Карточка «{task['title']}» создана (id {task['id']}, статус {task['status']}). "
            "Диспетчер (`reeve schedule`) отправит её свободному воркеру; итог появится "
            "в карточке — kanban_show покажет журнал запусков."
        )

    def list_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        status = str(args.get("status", "")).strip() or None
        store.recompute_ready()  # promotion is visible immediately in the listing
        tasks = store.list(status)
        if not tasks:
            return "Карточек нет" + (f" в статусе «{status}»." if status else ".")
        lines = [f"Карточек: {len(tasks)}:"]
        for task in tasks:
            parents = store.parents_of(task["id"])
            children = store.children_of(task["id"])
            extra = ""
            if parents:
                done = sum(1 for p in parents if p["status"] == "done")
                extra += f" · родители {done}/{len(parents)}"
            if children:
                extra += f" · детей: {len(children)}"
            lines.append(
                f"- [{task['id']}] {task['status']} · {task['title']} · "
                f"запусков без успеха подряд: {task['consecutive_failures']}{extra}"
            )
        return "\n".join(lines)

    def show_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        task_id = str(args.get("task_id", "")).strip()
        task = store.get(task_id)
        if task is None:
            return f"Ошибка: карточка «{task_id}» не найдена."
        runs = store.runs(task_id)
        run_lines = [
            f"- [{run['id'][:8]}] {run['status']}"
            + (f" · {run['summary'][:200]}" if run["summary"] else "")
            for run in runs
        ]
        parents = store.parents_of(task_id)
        children = store.children_of(task_id)
        tree = ""
        if parents:
            tree += "\nРодители (карточка ждёт их завершения):\n" + "\n".join(
                f"- [{p['id']}] {p['status']} · {p['title']}" for p in parents
            )
        if children:
            tree += "\nДети:\n" + "\n".join(
                f"- [{c['id']}] {c['status']} · {c['title']}" for c in children
            )
        return (
            f"Карточка [{task['id']}] {task['status']} · {task['title']}\n"
            f"{task['body']}\n{tree}\n\nЗапуски:\n" + ("\n".join(run_lines) or "(пока не запускалась)")
            + "\n\nЖурнал:\n" + (event_lines(store.events(task_id)) or "(пусто)")
        )

    def complete_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        ctx = worker_context_from_env()
        if ctx is None:
            return (
                "Ошибка: kanban_complete доступен только воркеру, которого запустил диспетчер "
                "(нет привязки REEVE_KANBAN_*). Оркестратор закрывает карточки через итоги воркеров."
            )
        try:
            task = store.complete(ctx, summary=str(args.get("summary", "")))
        except BoardError as exc:
            return f"Ошибка: {exc}"
        return f"Карточка «{task['title']}» закрыта (done). Итог записан в журнал."

    def block_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        ctx = worker_context_from_env()
        if ctx is None:
            return "Ошибка: kanban_block доступен только воркеру диспетчера (нет привязки REEVE_KANBAN_*)."
        try:
            task = store.block(ctx, reason=str(args.get("reason", "")))
        except BoardError as exc:
            return f"Ошибка: {exc}"
        return (
            f"Карточка «{task['title']}» заблокирована: {task['block_reason']}. "
            "Владелец или оркестратор разблокирует через kanban_unblock."
        )

    def heartbeat_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        ctx = worker_context_from_env()
        if ctx is None:
            return "Ошибка: kanban_heartbeat доступен только воркеру диспетчера."
        try:
            store.heartbeat(ctx)
        except BoardError as exc:
            return f"Ошибка: {exc}"
        return "Живой сигнал записан."

    def unblock_run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        try:
            task = store.unblock(str(args.get("task_id", "")).strip())
        except BoardError as exc:
            return f"Ошибка: {exc}"
        return f"Карточка «{task['title']}» снова готова ({task['status']}) — диспетчер отправит её воркеру."

    def approval(args: dict[str, Any], workdir: Path) -> None:
        del args, workdir  # the board is local state; card work runs guarded
        return None

    create = Tool(
        name="kanban_create",
        description=(
            "Создать карточку на доске задач для воркеров: title — что сделать, "
            "body — самодостаточная постановка (воркер работает в безлюдном режиме, "
            "переспросить некого). Диспетчер отправит карточку свободному воркеру "
            "автоматически. Для многошаговых работ, которые можно делегировать. "
            "Большую работу разбивайте на 2–6 карточек: parents — id карточек, "
            "которые должны завершиться раньше; новая карточка поедет к воркеру, "
            "когда все родители будут done (без parents — сразу)."
        ),
        parameters=json_object_schema(
            {
                "title": {"type": "string", "description": "Короткое название карточки"},
                "body": {"type": "string", "description": "Самодостаточная постановка задачи для воркера"},
                "parents": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "id карточек-родителей: эта поедет к воркеру после их завершения (для декомпозиции)",
                },
            },
            ["title"],
        ),
        approval=approval,
        run=create_run,
    )
    list_tool = Tool(
        name="kanban_list",
        description="Показать карточки доски (опционально с фильтром по статусу: todo/ready/running/done/blocked).",
        parameters=json_object_schema(
            {"status": {"type": "string", "description": "Фильтр по статусу (необязательно)"}},
            [],
        ),
        approval=approval,
        run=list_run,
    )
    show = Tool(
        name="kanban_show",
        description="Карточка целиком: постановка, статусы запусков, итоги и журнал.",
        parameters=json_object_schema(
            {"task_id": {"type": "string", "description": "id карточки из kanban_list"}},
            ["task_id"],
        ),
        approval=approval,
        run=show_run,
    )
    unblock = Tool(
        name="kanban_unblock",
        description="Разблокировать карточку, которую воркер заблокировал, и вернуть её в очередь воркеров.",
        parameters=json_object_schema(
            {"task_id": {"type": "string", "description": "id карточки"}},
            ["task_id"],
        ),
        approval=approval,
        run=unblock_run,
    )
    complete = Tool(
        name="kanban_complete",
        description=(
            "Закрыть свою карточку с итогом (только для воркера диспетчера): "
            "summary — что сделано и где результат. Защищено по запуску: чужую или "
            "устаревшую карточку закрыть нельзя."
        ),
        parameters=json_object_schema(
            {"summary": {"type": "string", "description": "Итог: что сделано, где результат"}},
            ["summary"],
        ),
        approval=approval,
        run=complete_run,
    )
    block = Tool(
        name="kanban_block",
        description="Заблокировать свою карточку, если продолжить невозможно (только для воркера): reason — почему.",
        parameters=json_object_schema(
            {"reason": {"type": "string", "description": "Причина блокировки"}},
            ["reason"],
        ),
        approval=approval,
        run=block_run,
    )
    heartbeat = Tool(
        name="kanban_heartbeat",
        description="Живой сигнал воркера: отметиться на доске во время долгой работы.",
        parameters=json_object_schema({}, []),
        approval=approval,
        run=heartbeat_run,
    )
    return (create, list_tool, show, unblock, complete, block, heartbeat)
