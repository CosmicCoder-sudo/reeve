"""The `delegate_task` tool: fresh-context subagents, one task or a batch.

The in-process MVP of a bigger engine's delegation: a child is a
brand-new agent loop built by the same runtime — unattended guard
(SCHEDULED), the parent's effective tool list minus `delegate_task`
itself (depth 1, no recursion), its own iteration budget. The parent
sees only the children's final texts; their token usage folds into
the parent's turn through a shared sink, so the per-turn report stays
complete. Available only where an owner could make use of delegation
(chat/server/telegram); scheduled jobs spend tokens on themselves.

The batch form (`tasks=[...]`) is the conveyor: several independent
goals fan out to parallel children in ONE call — each is a full agent
turn behind the unattended guard, results come back per-task in input
order, and a placeholder goal (тодо, «задача 2», `{file}`) is refused
before any tokens are spent. There are no dependencies between batch
tasks: if B needs A's output, delegate B after A returns.
"""

from __future__ import annotations

import json
import re
import threading
import time

from reeve.core.worktrees import note_for_owner
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from reeve.tools.registry import Tool, json_object_schema

MAX_DELEGATED_TEXT_CHARS = 4000
# Fan-out caps: children are full agent turns — without a budget one
# "decompose into subtasks!" instruction spawns an uncontrolled fleet.
MAX_CHILDREN_PER_SERIES = 6   # per tool instance (one dialog's lifetime)
MAX_BATCH_TASKS = 4           # tasks in one batch call
# Spend ceiling per delegate call: children launched lazily stop once the
# batch's accumulated child spend crosses it (already-running finish).
MAX_BATCH_TOKENS = 250_000
MAX_PARALLEL_CHILDREN = 3     # concurrent child turns (local machine politeness)
MIN_GOAL_CHARS_IN_BATCH = 10
_PLACEHOLDER_GOAL = re.compile(r"^\s*(тодо|todo|задача\s*\d+|task\s*\d+)\s*$", re.IGNORECASE)
_TEMPLATE_MARKER = re.compile(r"<[a-z_]+>|\{[a-z_]+\}", re.IGNORECASE)

# --------------------------------------------- контракт итога (output_schema)
# Per-task JSON-Schema contract: the child gets the schema in its context
# and must make its FINAL message one JSON object matching it; the parent
# validates with a strict subset checker (type/properties/required/items/
# enum) and allows exactly one correction turn — more retries make frontier
# models drop the fields they had right, and the schema is never re-pasted.
MAX_SCHEMA_CHARS = 4000
_JSON_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


def _strip_json_fences(text: str) -> str:
    """Models wrap JSON in markdown fences; the contract accepts both."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def _json_schema_errors(value: Any, schema: dict, path: str = "$") -> list[str]:
    """Validation errors of `value` against the supported schema subset
    (empty — the value conforms). Unknown schema keys are ignored: the
    contract travels in the child's context, not in a spec compliance test."""
    errors: list[str] = []

    def fail(message: str) -> None:
        errors.append(f"{path}: {message}")

    expected = schema.get("type")
    if isinstance(expected, list):
        if not any(_type_ok(value, t) for t in expected):
            fail(f"ожидался один из типов {expected}, получен {type(value).__name__}")
            return errors
    elif expected is not None and not _type_ok(value, expected):
        fail(f"ожидался тип {expected}, получен {type(value).__name__}")
        return errors

    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                fail(f"нет обязательного поля «{key}»")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value and isinstance(sub, dict):
                errors.extend(_json_schema_errors(value[key], sub, f"{path}.{key}"))
    elif isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, element in enumerate(value):
                errors.extend(_json_schema_errors(element, items, f"{path}[{i}]"))
    if "enum" in schema and isinstance(schema["enum"], list) and value not in schema["enum"]:
        fail(f"значение вне enum {schema['enum']}")
    return errors


def _type_ok(value: Any, declared: str) -> bool:
    if declared == "object":
        return isinstance(value, dict)
    if declared == "array":
        return isinstance(value, list)
    if declared == "string":
        return isinstance(value, str)
    if declared == "null":
        return value is None
    if declared == "boolean":
        return isinstance(value, bool)
    if declared == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if declared == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True  # undeclared type: accept


def _validate_child_output(final_text: str, schema: dict) -> tuple[Any | None, str | None]:
    """(parsed, None) — the final text conforms; (None, errors) — it does not."""
    candidate = _strip_json_fences(final_text)
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        return None, "итог не является корректным JSON"
    errors = _json_schema_errors(value, schema)
    if errors:
        return None, "; ".join(errors[:6])
    return value, None


def _contract_block(schema: dict) -> str:
    return (
        "\n\n[КОНТРАКТ ВЫВОДА] Твое ФИНАЛЬНОЕ сообщение должно быть ровно одним JSON-объектом "
        "строго по схеме ниже — без markdown-заборов и пояснений. Проверка строгая: несоответствие "
        "= подзадача провалена и будет один раз возвращена тебе с текстом ошибок. Схема:\n"
        + json.dumps(schema, ensure_ascii=False)
    )


# The child's report contract, appended to every delegated task: a fresh
# child answers about ITS run, and a predictable shape lets the parent
# assemble the batch honestly (a wall of prose hides a half-done task).
_REPORT_CONTRACT = (
    "\n\n[Формат итога] Последнее сообщение — краткий отчёт по форме: "
    "«ИТОГ:» — одна строка о результате; «СДЕЛАНО:» — что именно выполнено; "
    "«ФАЙЛЫ:» — какие файлы созданы или изменены (если были); "
    "«НЕ УСПЕЛО:» — что осталось и почему (если есть). Без вступлений и воды."
)
# The parent names at most this many ledger files per child (the full list
# lives in the child's session).
MAX_REPORT_FILES = 12


def _schema_problem(schema: Any) -> str | None:
    """Honest refusal for a schema we cannot hold the child to."""
    if not isinstance(schema, dict):
        return "output_schema должен быть JSON-объектом (схемой)"
    if len(json.dumps(schema, ensure_ascii=False)) > MAX_SCHEMA_CHARS:
        return f"output_schema больше {MAX_SCHEMA_CHARS // 1000} КБ — сократите схему"
    if "type" not in schema:
        return "output_schema без type — укажите хотя бы тип (например object)"
    return None


def _normalize_tasks(args: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Single `task` → one-entry list; `tasks` validated; None + reason on junk.
    Per-task output_schema (a JSON Schema dict) rides along and is checked here —
    a broken contract must be refused before any child spend."""
    single = str(args.get("task", "")).strip()
    raw_tasks = args.get("tasks")
    single_schema = args.get("output_schema")
    if single_schema is not None:
        problem = _schema_problem(single_schema)
        if problem:
            return [], f"Ошибка: {problem}."
    if raw_tasks is None:
        if not single:
            return [], "Ошибка: пустая задача — сформулируйте, что именно сделать."
        return [{"task": single, "workdir": str(args.get("workdir", "")).strip(),
                 "output_schema": single_schema}], None
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return [], "Ошибка: tasks — непустой список задач ({task, workdir})."
    if len(raw_tasks) > MAX_BATCH_TASKS:
        return [], (
            f"Ошибка: не больше {MAX_BATCH_TASKS} задач за один батч (получено {len(raw_tasks)}). "
            "Разбейте работу на несколько вызовов или карточки канбана."
        )
    tasks: list[dict[str, str]] = []
    for item_number, item in enumerate(raw_tasks, 1):
        if not isinstance(item, dict) or not str(item.get("task", "")).strip():
            return [], "Ошибка: каждая запись tasks — объект {task, workdir?} с непустым task."
        schema = item.get("output_schema")
        if schema is not None:
            problem = _schema_problem(schema)
            if problem:
                return [], f"Ошибка: задача {item_number}: {problem}."
        tasks.append(
            {"task": str(item.get("task", "")).strip(), "workdir": str(item.get("workdir", "")).strip(),
             "output_schema": schema}
        )
    if len(tasks) > 1:
        # Quality gate before any spend: a batch of placeholder goals is a
        # template the model forgot to expand — refuse honestly, name why.
        for index, item in enumerate(tasks, 1):
            goal = item["task"]
            if len(goal) < MIN_GOAL_CHARS_IN_BATCH:
                return [], (
                    f"Ошибка: задача {index} слишком коротка для батча (<{MIN_GOAL_CHARS_IN_BATCH} "
                    "символов) — сформулируйте самодостаточные постановки."
                )
            if _PLACEHOLDER_GOAL.match(goal) or _TEMPLATE_MARKER.search(goal):
                return [], (
                    f"Ошибка: задача {index} похожа на заглушку («{goal[:40]}») — "
                    "в батче каждая постановка должна быть развёрнутой и самодостаточной."
                )
    return tasks, None


def build_delegate_task_tool(
    settings: Any,
    *,
    child_enabled: list[str],
    record: Any,
    scope_box: dict | None = None,
    worktree_factory: Any = None,
    notices_box: dict | None = None,
    storage: Any = None,
) -> Tool:
    """A tool bound to one parent context.

    `child_enabled` is the parent's effective list minus `delegate_task`;
    `record(usage, api_calls)` is the loop's sink for token accounting;
    `scope_box` carries the parent loop, so a child runs TRACKED in the
    parent's interrupt scope — a parent stop reaches the child (the whole
    subtree dies together), and the child's own stops never leak back up.
    Each call of THIS tool instance counts against the fan-out cap: the
    counter lives in the closure, so one parent dialog cannot spawn an
    uncontrolled fleet of children.
    `worktree_factory` (opt-in [agent] worktree_isolation) gives each
    child targeting the parent's folder its own git worktree; merge-back
    stays the owner's decision and a failed isolation downgrades silently.
    `notices_box` enables background=true: finished children append their
    summaries there, and the loop drains the box at iteration boundaries
    (the same discipline as the background-process notices).
    """
    lock = threading.Lock()
    # Serializes CHILD CONSTRUCTION only (Storage init + migrations race
    # when two children start at once); the children still RUN in parallel.
    build_lock = threading.Lock()

    def _parent_scope():
        """The parent loop's interrupt scope — resolved at RUN time: the
        box is filled by build_loop only after the tool is assembled."""
        if scope_box is None:
            return None
        return getattr(scope_box.get("loop"), "scope", None)

    def _record_threadsafe(usage: Any, calls: int) -> None:
        with lock:
            record(usage, calls)

    def _run_child(task_text: str, target: Path, schema: dict | None = None,
                   spend: dict | None = None) -> dict[str, Any]:
        from reeve.core.loop import (
            EXIT_CONTENT_FILTER,
            EXIT_FINAL_TEXT,
            EXIT_INTERRUPTED,
            EXIT_ITERATIONS_LIMIT,
            EXIT_LENGTH_LIMIT,
            EXIT_PROVIDER_ERROR,
        )
        from reeve.runtime import build_loop  # local import: runtime builds this tool

        from reeve.approval import Mode
        from reeve.storage import StorageDamaged

        # The child's Storage init can lose a transient race against the
        # parent's own heal on a busy database — one patient retry rides
        # it out instead of dying before the first turn.
        child = None
        for attempt in range(2):
            try:
                with build_lock:
                    child = build_loop(
                        settings,
                        Mode.SCHEDULED,
                        workdir=target,
                        platform="scheduled",
                        _enabled_override=child_enabled,
                    )
                break
            except StorageDamaged:
                if attempt == 1:
                    raise
                time.sleep(0.4)
        # The output contract (per-task output_schema) replaces the report
        # contract: the final message must be one JSON object by the schema.
        contract = _contract_block(schema) if schema is not None else None
        started = time.monotonic()
        try:
            scope = _parent_scope()
            if scope is not None:
                # Tracked for exactly this run: a parent stop interrupts the
                # child at its next iteration; the registration is undone
                # here, so nothing leaks after the child finishes.
                with scope.track(child):
                    result = child.run(task_text + (contract or _REPORT_CONTRACT))
            else:
                result = child.run(task_text + (contract or _REPORT_CONTRACT))
        finally:
            storage = getattr(child, "_storage", None)
            if storage is not None:
                try:
                    storage.close()
                except Exception:  # noqa: BLE001 — closing must never break the turn
                    pass
        seconds = time.monotonic() - started
        _record_threadsafe(result.usage, result.api_calls)
        if spend is not None:
            with lock:
                spend["tokens"] += result.usage.total_tokens
        files: list[str] = []
        checkpoints = getattr(child, "_checkpoints", None)
        if checkpoints is not None:
            try:
                # What the child actually wrote, from the write ledger —
                # objective, unlike the summary's own claims.
                files = sorted(checkpoints.agent_written(target))[:MAX_REPORT_FILES]
            except Exception:  # noqa: BLE001 — a ledger miss must not fail the report
                files = []
        if result.exit_reason == EXIT_FINAL_TEXT:
            text = result.final_text.strip() or "(подзадача вернула пустой ответ)"
            data = None
            if schema is not None:
                # The contract verdict: parse + validate, ONE correction turn
                # carrying the validation errors verbatim (more retries make
                # models drop the fields they had right; the schema is never
                # re-pasted — the child still has it in its context).
                parsed, errors = _validate_child_output(text, schema)
                if errors is None:
                    data = parsed  # the happy path: first answer already conforms
                if errors is not None:
                    retry_message = (
                        "Твой предыдущий итог не прошёл контракт вывода. Ошибки валидации: "
                        + errors
                        + ". Верни исправленный ФИНАЛЬНЫЙ ответ — только JSON по схеме из твоего контекста."
                    )
                    retry_started = time.monotonic()
                    retry = child.run(retry_message)
                    _record_threadsafe(retry.usage, retry.api_calls)
                    seconds += time.monotonic() - retry_started
                    corrected = (retry.final_text or "").strip()
                    parsed, errors = _validate_child_output(corrected, schema)
                    if errors is not None:
                        return {
                            "status": "failed",
                            "summary": (
                                "Итог не соответствует контракту вывода после одного исправления. "
                                f"Ошибки: {errors[:400]}"
                            ),
                            "files": files,
                            "seconds": round(seconds, 1),
                            "session_id": result.session_id or "",
                        }
                    data = parsed
                    text = corrected
            if len(text) > MAX_DELEGATED_TEXT_CHARS:
                text = text[:MAX_DELEGATED_TEXT_CHARS] + "…(обрезано — детали в сессии подзадачи)"
            return {
                "status": "completed",
                "summary": text,
                "files": files,
                "data": data,
                "seconds": round(seconds, 1),
                "session_id": result.session_id or "",
            }
        if result.exit_reason == EXIT_INTERRUPTED:
            honest = "остановлена владельцем вместе с родительским ходом"
        else:
            honest = {
                EXIT_ITERATIONS_LIMIT: "упёрлась в лимит итераций",
                EXIT_PROVIDER_ERROR: f"ошибка провайдера: {getattr(result, 'error', None)}",
                EXIT_LENGTH_LIMIT: "ответ обрезан по лимиту вывода модели",
                EXIT_CONTENT_FILTER: "запрос отклонён фильтром провайдера",
            }.get(result.exit_reason, f"не завершена: {result.exit_reason}")
        return {
            "status": "failed",
            "summary": (
                f"Подзадача {honest}. Честный итог владельцу: что успела и чего не хватает."
            ),
            "files": files,
            "seconds": round(seconds, 1),
            "session_id": result.session_id or "",
        }

    def run(args: dict[str, Any], workdir: Path) -> str:
        # Продолжение завершённого ребёнка: его сессия восстанавливается,
        # message становится следующим ходом. Бюджет серии считает и его.
        continue_session = str(args.get("continue_session", "")).strip()
        message = str(args.get("message", "")).strip()
        if continue_session or message:
            if args.get("task") or args.get("tasks") or args.get("background"):
                return (
                    "Ошибка: continue_session несовместим с task/tasks/background — "
                    "это отдельный вызов: продолжение существующего ребёнка."
                )
            if not continue_session or not message:
                return "Ошибка: нужны оба аргумента — continue_session и message."
            with lock:
                budget_left = MAX_CHILDREN_PER_SERIES - fan_out[0]
                if budget_left <= 0:
                    return (
                        f"Ошибка: бюджет делегирования исчерпан ({MAX_CHILDREN_PER_SERIES} "
                        "подзадач за эту серию вызовов). Начните новый ход — лимит сбросится."
                    )
                fan_out[0] += 1
            if storage is None:
                return "Ошибка: продолжение ребёнка недоступно (нет хранилища)."
            try:
                full_id = storage.find_session_by_prefix(continue_session)
            except ValueError as exc:
                return f"Ошибка: {exc}"
            if not full_id:
                return f"Ошибка: сессия «{continue_session}» не найдена."
            transcript = storage.get_messages(full_id)
            if len(transcript) < 2:
                return f"Ошибка: сессия «{full_id[:8]}» пуста — продолжать нечего."
            from reeve.approval import Mode  # same imports as _run_child
            from reeve.runtime import build_loop  # local import: as in _run_child

            workdir_child = storage.session_workdir(full_id) or workdir
            with build_lock:
                child = build_loop(
                    settings,
                    Mode.SCHEDULED,
                    workdir=Path(workdir_child),
                    platform="scheduled",
                    _enabled_override=child_enabled,
                )
            child.restore(transcript, full_id)
            scope = _parent_scope()
            started = time.monotonic()
            if scope is not None:
                with scope.track(child):
                    result = child.run(message)
            else:
                result = child.run(message)
            _record_threadsafe(result.usage, result.api_calls)
            seconds = time.monotonic() - started
            text = result.final_text.strip() or "(ребёнок ответил пусто)"
            if len(text) > MAX_DELEGATED_TEXT_CHARS:
                text = text[:MAX_DELEGATED_TEXT_CHARS] + "…(обрезано — детали в сессии)"
            return (
                f"Продолжение ребёнка {full_id[:8]} завершено ({round(seconds, 1)} с):\n\n{text}\n\n"
                f"Следующий ход: continue_session=\"{full_id}\"."
            )


        tasks, error = _normalize_tasks(args)
        if error is not None:
            return error
        with lock:
            budget_left = MAX_CHILDREN_PER_SERIES - fan_out[0]
            if budget_left <= 0:
                return (
                    f"Ошибка: бюджет делегирования исчерпан ({MAX_CHILDREN_PER_SERIES} подзадач "
                    "за эту серию вызовов). Остальное выполните сами — вы располагаете теми "
                    "же инструментами, или завершите ход и начните новый с делегированием."
                )
            if len(tasks) > budget_left:
                return (
                    f"Ошибка: в бюджете осталось {budget_left} подзадач, а запрошено {len(tasks)}. "
                    "Сократите батч — остаток можно делегировать следующим вызовом."
                )
            fan_out[0] += len(tasks)

        parent_loop = scope_box.get("loop") if scope_box is not None else None
        if parent_loop is not None and getattr(parent_loop, "_interrupt_requested", False):
            return (
                "Ошибка: ход уже остановлен владельцем — подзадачи не запускаются. "
                "Завершите ход честным итогом."
            )

        # Фоновый режим: управление возвращается сразу, дети работают в
        # потоках-демонах, итоги складываются в notices_box — цикл вычитает
        # их на границах итераций (та же дисциплина, что у фоновых процессов).
        background = bool(args.get("background", False)) and notices_box is not None
        if background and not args.get("tasks"):
            return (
                "Ошибка: фоновый режим — только для батча tasks=[...]: одиночная "
                "подзадача и так блокирует ход ненамного дольше."
            )

        def _notice(text: str) -> None:
            if notices_box is not None:
                with lock:
                    notices_box.setdefault("notices", []).append(text)

        def _run_background(index: int, item: dict[str, str], target: Path, info: dict | None) -> None:
            entry = _run_child(item["task"], target, schema=item.get("output_schema"))
            mark = "готово" if entry["status"] == "completed" else "не завершена"
            summary = entry["summary"]
            if entry["status"] != "completed":
                summary = f"подзадача не завершилась: {summary}"
            if entry.get("data") is not None:
                summary += "\nJSON итога: " + json.dumps(entry["data"], ensure_ascii=False)[:600]
            files_note = _files_note(entry)
            _notice(
                f"Фоновая подзадача {index}/{len(tasks)} «{item['task'][:60]}» — {mark}. "
                f"Итог: {summary[:400]}{files_note}"
                + (f" (сессия: {entry['session_id'][:8]})" if entry["session_id"] else "")
            )

        def _launch_background() -> str:
            started = []
            for index, item in enumerate(tasks, 1):
                target, info = _isolated_target(item, index)
                thread = threading.Thread(
                    target=_run_background,
                    args=(index, item, target, info),
                    name=f"reeve-delegate-{index}",
                    daemon=True,
                )
                thread.start()
                started.append(f"«{item['task'][:50]}»")
            return (
                f"Запущено {len(tasks)} подзадач В ФОНЕ (не ждите их в этом ответе): "
                + "; ".join(started)
                + ". Продолжайте работу; итоги каждой придут уведомлениями "
                "[Фоновая подзадача] на границах итераций этого и следующего ходов."
            )


        def _target_of(item: dict[str, str]) -> Path:
            raw = item["workdir"]
            return Path(raw).expanduser().resolve() if raw else workdir

        def _isolated_target(item: dict[str, str], index: int) -> tuple[Path, dict[str, str] | None]:
            """The child's workdir: a dedicated git worktree when isolation
            is on and the child targets the parent's folder; anything the
            model named explicitly stays as asked; failure → downgrade."""
            target = _target_of(item)
            if worktree_factory is None or target != workdir:
                return target, None
            info = worktree_factory(workdir, f"{index}-{int(time.time())}")
            if info is None:
                return target, None
            return Path(info["path"]), info

        def _files_note(entry: dict[str, Any]) -> str:
            """The child's own writes, straight from the ledger — objective."""
            files = entry.get("files") or []
            if not files:
                return ""
            return "\nФайлы подзадачи (по журналу правок): " + ", ".join(files)

        if background:
            return _launch_background()

        if len(tasks) == 1:
            target, info = _isolated_target(tasks[0], 1)
            entry = _run_child(tasks[0]["task"], target, schema=tasks[0].get("output_schema"))
            session_note = (
                f" (сессия подзадачи: {entry['session_id'][:8]})" if entry["session_id"] else ""
            )
            note = f"\n\n{note_for_owner(info)}" if info is not None else ""
            files_note = _files_note(entry)
            if entry["status"] == "completed":
                return (
                    f"Подзадача выполнена{session_note}:\n\n{entry['summary']}{files_note}{note}\n"
                    f"Сессия ребёнка: {entry['session_id']}"
                )
            return entry["summary"] + files_note + note

        plans = [_isolated_target(item, index) for index, item in enumerate(tasks, 1)]
        workers = min(len(tasks), MAX_PARALLEL_CHILDREN)
        parent_loop = scope_box.get("loop") if scope_box is not None else None

        def progress(brief: str) -> None:
            if parent_loop is not None:
                try:
                    parent_loop.emit_child_progress(brief)
                except Exception:  # noqa: BLE001 — progress must never break the batch
                    pass

        entries: list[Any] = [None] * len(tasks)
        done = 0
        batch_spend = {"tokens": 0}
        # Lazy submission under the spend ceiling: at most `workers` children
        # run at once; the next launches only while the batch spend is under
        # the ceiling. An over-budget batch stops GROWING — already-running
        # children finish, the rest are refused honestly.
        pending = list(enumerate(zip(tasks, plans), 1))
        import concurrent.futures as _cf

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {}

            def _submit(index: int, item: dict[str, str], plan_pair: tuple[Path, dict | None]) -> None:
                target, info = plan_pair
                futures[pool.submit(_run_child, item["task"], target,
                                    item.get("output_schema"), batch_spend)] = (index, item["task"])
                progress(f"запущена подзадача {index}/{len(tasks)}: {item['task'][:70]}")

            while pending and len(futures) < workers:
                index, (item, plan_pair) = pending.pop(0)
                _submit(index, item, plan_pair)
            while futures:
                done_set = _cf.wait(list(futures), return_when=_cf.FIRST_COMPLETED).done
                for done_future in done_set:
                    index, task_text = futures.pop(done_future)
                    entries[index - 1] = done_future.result()
                    done += 1
                    progress(f"готово {done}/{len(tasks)}: {task_text[:70]}")
                # Refill the window: the next children launch only while the
                # batch spend is under the ceiling.
                while pending and batch_spend["tokens"] < MAX_BATCH_TOKENS and len(futures) < workers:
                    index, (item, plan_pair) = pending.pop(0)
                    _submit(index, item, plan_pair)
        for index, (item, plan_pair) in pending:  # never launched: over the ceiling
            entries[index - 1] = {
                "status": "failed",
                "summary": (
                    f"Не запущена: потолок расхода батча ({MAX_BATCH_TOKENS // 1000}k токенов) "
                    "исчерпан предыдущими подзадачами."
                ),
                "files": [],
                "seconds": 0.0,
                "session_id": "",
            }
        progress(f"готово {done}/{len(tasks)} из {len(tasks)} (потолок расхода: "
                 f"{MAX_BATCH_TOKENS // 1000}k токенов на батч)")
        lines = [f"Батч из {len(tasks)} подзадач завершён:"]
        child_ids = [e["session_id"] for e, (_t, _i) in zip(entries, plans) if e["session_id"]]
        if child_ids:
            lines.append(f"Сессии детей: {', '.join(child_ids)}")
        for index, (entry, (_target, info)) in enumerate(zip(entries, plans), 1):
            mark = "✓" if entry["status"] == "completed" else "✗"
            session_note = (
                f" · сессия: {entry['session_id'][:8]}" if entry["session_id"] else ""
            )
            lines.append(f"\n— Задача {index} {mark} ({entry['seconds']} с{session_note}):")
            lines.append(entry["summary"])
            files_note = _files_note(entry)
            if files_note:
                lines.append(files_note.lstrip("\n"))
            if info is not None:
                lines.append(note_for_owner(info))
        failed = sum(1 for entry in entries if entry["status"] != "completed")
        if failed:
            lines.append(
                f"\nИтог: {len(entries) - failed} выполнено, {failed} с ошибкой — "
                "перескажите владельцу честно."
            )
        return "\n".join(lines)

    fan_out = [0]  # per-tool-instance counter (the closure IS the budget)

    return Tool(
        name="delegate_task",
        description=(
            "Поручить работу свежим агентам с чистым контекстом (без этой истории "
            "диалога): одна задача — task (с workdir по желанию); несколько "
            "НЕзависимых задач — tasks: список {task, workdir}, они пойдут "
            "параллельно. Дети исполняются в безлюдном режиме: опасные действия "
            "запрещены, переспросить некого. Задачи батча не зависят друг от "
            "друга: если Б нужен результат А — делегируйте Б после возврата А. "
            "Вложенный делегат запрещён (глубина 1). Расходует токены — каждый ход "
            "детей прибавляется к вашему отчёту. Полезно для объёмной рутины: "
            "перечитать много файлов, собрать сводки, — не замусоривая диалог."
        ),
        parameters=json_object_schema(
            {
                "task": {
                    "type": "string",
                    "description": "Самодостаточная задача для подагента (одиночная форма)",
                },
                "workdir": {
                    "type": "string",
                    "description": "Рабочая папка подагента (по умолчанию — текущая)",
                },
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "task": {"type": "string", "description": "Самодостаточная задача"},
                            "workdir": {"type": "string", "description": "Рабочая папка (необязательно)"},
                        },
                        "required": ["task"],
                    },
                    "description": "Батч из 2–4 независимых задач: параллельные дети, итоги по каждой",
                },
                "output_schema": {
                    "type": "object",
                    "description": "JSON-схема контракта итога (одиночная форма): финальный ответ подагента "
                    "должен быть JSON-объектом по этой схеме; при провале — один исправительный ход",
                },
                "continue_session": {
                    "type": "string",
                    "description": "Продолжить завершённого ребёнка: id (или префикс id) его сессии; "
                    "в паре с message — следующий ход в ЕГО диалоге",
                },
                "message": {
                    "type": "string",
                    "description": "Сообщение ребёнку при continue_session (например: «доделай остаток»)",
                },
                "background": {
                    "type": "boolean",
                    "description": "Если пользователь просит фоновый/параллельный режим или задачи долгие "
                    "(сборка, тесты, обходы) — ставь true: управление вернётся сразу, дети доработают в фоне, "
                    "итоги придут уведомлениями [Фоновая подзадача] на границах итераций",
                },
            },
            [],
        ),
        # Free: the children run behind the unattended guard by construction,
        # and they have strictly fewer tools than the parent (no recursion).
        approval=lambda args, workdir: None,
        run=run,
    )
