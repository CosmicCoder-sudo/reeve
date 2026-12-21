"""The `schedule_job` tool: the agent puts work on its own calendar.

The owner says "напомни 28-го заплатить взносы" and the model creates a
job itself instead of sending the owner to the terminal. This is safe by
construction, not by permission: every job runs in the unattended SCHEDULED
guard mode where the refusal explanations apply — a scheduled task can never
do more than the owner could get by writing the same job with `reeve jobs
add`. The tool is therefore free in every mode; the store still validates
name uniqueness, the schedule form and the one-shot moment.

One schedule form is required, mirroring the CLI: `cron` (5 fields),
`every_minutes` (interval), `run_at` (a single moment, local time) — or a
free-form `schedule` phrase («ежедневно в 9:00», «каждые 30 мин»), which
the store normalizes. Script jobs (no model) are owner-only: the tool has
no script surface and refuses the attempt explicitly, so an unattended
model cannot smuggle a shell command into the calendar.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.scheduler.store import JobError, JobStore, schedule_label
from reeve.tools.registry import Tool, json_object_schema


def build_schedule_tool(store: JobStore) -> Tool:
    """A tool bound to the machine's job store."""

    def run(args: dict[str, Any], workdir: Path) -> str:
        name = str(args.get("name", "")).strip()
        task = str(args.get("task", "")).strip()
        if str(args.get("script", "")).strip():
            return (
                "Ошибка: задания-скрипты (запуск shell-команд без модели) создаёт "
                "только владелец через CLI: reeve jobs add --script. Доступное вам "
                "содержимое задания — промпт (task)."
            )
        cron = str(args.get("cron", "")).strip()
        raw_minutes = args.get("every_minutes")
        try:
            every_minutes = int(raw_minutes) if raw_minutes is not None else 0
        except (TypeError, ValueError):
            every_minutes = 0
        run_at = str(args.get("run_at", "")).strip()
        schedule = str(args.get("schedule", "")).strip()
        model = str(args.get("model", "")).strip()
        context_from = str(args.get("context_from", "")).strip()
        try:
            job = store.add(
                name=name,
                task=task,
                workdir=workdir,
                cron=cron,
                every_minutes=every_minutes,
                run_at=run_at,
                schedule=schedule,
                model=model,
                context_from=context_from,
            )
        except JobError as exc:
            return (
                f"Ошибка: {exc}. Задание не создано; исправьте аргументы "
                "и вызовите schedule_job ещё раз."
            )
        return (
            f"Задание «{job.name}» (id {job.id}) создано: {schedule_label(job)}. "
            f"Следующий запуск: {job.next_run_at} (локальное время), рабочая папка: {job.workdir}. "
            "Выполняет фоновый цикл reeve schedule (или Telegram-гейтвей); промпт задания "
            "исполняется в безлюдном режиме — опасные действия там запрещены стражем, "
            "поэтому задача должна быть самодостаточной. Удалить: reeve jobs rm "
            f"{job.name}."
        )

    def approval(args: dict[str, Any], workdir: Path) -> None:
        # Free everywhere: the job itself later runs behind the unattended
        # guard, so scheduling cannot smuggle a dangerous action through.
        return None

    return Tool(
        name="schedule_job",
        description=(
            "Создать задание по расписанию (напоминание или регулярная задача). "
            "Одна форма: cron («5 7 * * *»), every_minutes (интервал в минутах), "
            "run_at («ГГГГ-ММ-ДД ЧЧ:ММ» — однократно) или schedule — фраза "
            "естественным языком («ежедневно в 9:00», «каждые 30 мин», «через 2ч», "
            "«по будням в 9am»). Задача (task) должна быть самодостаточной: "
            "в момент исполнения никто не сможет что-то уточнить, а опасные "
            "действия запрещены. Каждый запуск расходует токены."
        ),
        parameters=json_object_schema(
            {
                "name": {"type": "string", "description": "Короткое уникальное имя задания"},
                "task": {"type": "string", "description": "Что сделать: самодостаточная задача для агента"},
                "cron": {"type": "string", "description": "Расписание из 5 полей, например «0 9 * * 1»"},
                "every_minutes": {"type": "integer", "description": "Интервал в минутах, например 30"},
                "run_at": {"type": "string", "description": "Момент однократного запуска: «ГГГГ-ММ-ДД ЧЧ:ММ»"},
                "schedule": {
                    "type": "string",
                    "description": "Расписание фразой: «ежедневно в 9:00», «каждые 30 мин», «через 2ч», «по будням в 9am»",
                },
                "model": {
                    "type": "string",
                    "description": "Закрепить модель для задания (например, дешёвую для рутины); по умолчанию — модель конфига",
                },
                "context_from": {
                    "type": "string",
                    "description": "id сессии из session_search: каждый запуск продолжит её копию (брифы, ведение проекта)",
                },
            },
            ["name", "task"],
        ),
        approval=approval,
        run=run,
    )
