"""Cron blueprints: a small catalog of ready, persona-neutral jobs.

Each blueprint is a prompt + schedule the owner installs by name; the
prompt is a template filled with the working folder. They demonstrate
the scheduler's idioms (digest, overview, reminders) without pretending
to know the owner's business — the tasks reference only what a local
agent honestly sees: files in the working folder and its own schedule.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Blueprint:
    name: str
    title: str
    schedule: str  # a human phrase for parse_schedule_phrase
    task: str      # {workdir} is substituted with the install folder


BLUEPRINTS: tuple[Blueprint, ...] = (
    Blueprint(
        name="morning-folder-digest",
        title="Утренний дайджест рабочей папки",
        schedule="ежедневно в 9:00",
        task=(
            "Утренний дайджест папки {workdir}: перечитай list_files и свежие "
            "файлы (изменённые за последние сутки, если видно), перечисли, что "
            "изменилось с прошлой проверки, что требует внимания владельца, и "
            "дай короткий план на день. Без выдумок: если изменений нет — так и "
            "скажи в одну строку."
        ),
    ),
    Blueprint(
        name="weekly-overview",
        title="Недельный обзор работы",
        schedule="every friday 17:00",
        task=(
            "Недельный обзор по папке {workdir}: просмотр файлов и заметок, "
            "краткая сводка — что сделано на этой неделе, что зависло, какие "
            "вопросы к владельцу накопились. Уложись в 10 пунктов."
        ),
    ),
    Blueprint(
        name="reminder-batch",
        title="Сбор напоминаний в одну пачку",
        schedule="every 4h",
        task=(
            "Собери из заметок и файлов папки {workdir} всё, что помечено как "
            "напоминание, просроченное или «не забыть», и выдай одной пачкой "
            "списком с приоритетом. Пусто — ответь одной строкой «напоминаний нет»."
        ),
    ),
    Blueprint(
        name="backup-nudge",
        title="Ежедневная проверка бэкапа",
        schedule="ежедневно в 21:00",
        task=(
            "Проверь папку {workdir}: перечисли файлы, менявшиеся сегодня, и "
            "напомни владельцу, если среди них есть важные, которые ещё не "
            "скопированы из рабочей папки. Не выполняй копирование сам — "
            "только сообщи список."
        ),
    ),
)


def get_blueprint(name: str) -> Blueprint | None:
    for blueprint in BLUEPRINTS:
        if blueprint.name == name:
            return blueprint
    return None


def render_task(blueprint: Blueprint, workdir: str | Path) -> str:
    return blueprint.task.format(workdir=str(workdir))


def listing() -> str:
    """Human-readable catalog for `reeve jobs blueprints`."""
    lines = ["Готовые шаблоны заданий (установка: reeve jobs install-blueprint <имя>):"]
    for blueprint in BLUEPRINTS:
        lines.append(f"  {blueprint.name} — {blueprint.title} · расписание: {blueprint.schedule}")
    return "\n".join(lines)
