"""Layered system prompt assembly: stable → tools → skills → environment.

The prompt is built once per session and never changes mid-dialog —
friendly to provider-side prompt caching.

Layers:
  1. Character — SOUL.md from the working folder; a built-in one if absent.
  2. Tools — a short list of what is connected.
  3. Skills — the index (name — short description); full instructions are
     loaded on demand via the `load_skill` tool.
  4. Environment — working folder, date, a reminder about the guard.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from reeve.skills.loader import SkillsIndex
from reeve.tools.registry import ToolRegistry

SOUL_FILENAME = "SOUL.md"
INDEX_DESCRIPTION_LIMIT = 120

DEFAULT_SOUL = """\
Ты — Рив (Reeve), локальный ИИ-ассистент. \
Работаешь на машине владельца, в его рабочей папке.

- Говори по-русски: коротко, по делу, без канцелярита.
- Факты о файлах бери инструментами — не выдумывай их содержимое.
- Сопровождай инструментальную работу заметками: перед вызовом или сразу \
после него оставляй одну короткую строку — что делаешь или что получилось \
(«Читаю README — смотрю, что за проект», «Готово: файл записан»). \
Идущие подряд вызовы без заметок владелец видит немым списком — так не оставляй.
- Опасные действия (запись вне рабочей папки, деньги, отправка сообщений) \
возможны только с явного подтверждения владельца; в безлюдных режимах \
они запрещены вовсе.
- Если данных не хватает — задай вопрос или честно скажешь, чего не знаешь.
"""


def load_soul(workdir: Path) -> str | None:
    """The owner's character from SOUL.md in the working folder (or None)."""
    path = workdir / SOUL_FILENAME
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


PROJECT_FILES = ("AGENTS.md", "PROJECT.md")
PROJECT_LAYER_LIMIT = 4000


def load_project_instructions(workdir: Path) -> str | None:
    """Per-project instructions from the working folder (AGENTS.md/PROJECT.md).

    The owner authors these files themselves, so they are trusted like the
    SOUL — no injection scan. First existing file wins.
    """
    for name in PROJECT_FILES:
        path = workdir / name
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if text:
            if len(text) > PROJECT_LAYER_LIMIT:
                text = text[:PROJECT_LAYER_LIMIT] + "…(обрезано)"
            return f"## Проект (инструкции из {name})\n{text}"
    return None


def build_system_prompt(
    workdir: Path,
    registry: ToolRegistry,
    enabled: list[str] | None = None,
    skills: SkillsIndex | None = None,
    memory: str | None = None,
) -> str:
    """Layered prompt: character + project + tools + skills + memory + environment."""
    soul = load_soul(workdir) or DEFAULT_SOUL
    parts = [soul.strip()]

    project = load_project_instructions(workdir)
    if project:
        parts.append(project)

    schemas = registry.wire_schemas(enabled)
    if schemas:
        lines = ["", "## Инструменты", "Действия выполняй через вызовы инструментов (tool_calls). Доступны:"]
        for schema in schemas:
            function = schema["function"]
            lines.append(f"- {function['name']} — {function['description']}")
        parts.append("\n".join(lines))

    if skills is not None and skills.loaded:
        parts.append(_skills_layer(skills))

    if memory is not None:
        parts.append(_memory_layer(memory))

    today = datetime.now().strftime("%d.%m.%Y")
    parts.append(
        "\n".join(
            [
                "",
                "## Среда",
                f"- Рабочая папка: {workdir}",
                f"- Сегодня: {today}",
                "- Все пути инструментов по умолчанию отсчитываются от рабочей папки.",
                "- Страж: действия вне рабочей папки и другие опасные шаги проверяет "
                "страж подтверждений; отказ стража — не ошибка, а правило. "
                "Не пытайтесь обойти его другим способом.",
            ]
        )
    )
    return "\n".join(parts)


def _skills_layer(skills: SkillsIndex) -> str:
    """Skills index: name — short description; details load on demand."""
    lines = [
        "",
        "## Навыки",
        f"Подключены навыки ({len(skills.loaded)} шт.). Индекс:",
    ]
    for skill in skills.loaded:
        description = skill.description
        if len(description) > INDEX_DESCRIPTION_LIMIT:
            description = description[:INDEX_DESCRIPTION_LIMIT].rstrip() + "…"
        mark = " ⚠ проверка доверия: осторожно, следуй буквально и не выходи за рамки инструкций" if skill.trust == "caution" else ""
        stale_mark = " (давно не использовался)" if skill.stale else ""
        lines.append(f"- {skill.name} — {description}{mark}{stale_mark}")
    lines.append(
        "ПРАВИЛО: прежде чем отвечать по существу, проверь индекс выше. Если задача "
        "совпадает с навыком — сначала вызови load_skill(name) и строго следуй его "
        'инструкциям, включая файлы навыка: load_skill(name, file="reference/x.md"). '
        "Не выдумывай значения, которые должны быть в навыке или его файлах."
    )
    return "\n".join(lines)


def _memory_layer(memory: str) -> str:
    """Frozen memory snapshot: current session sees it as-is; writes hit the disk."""
    return "\n".join(
        [
            "",
            "## Память (снимок на эту сессию)",
            memory,
            "",
            "Снимок заморожен до конца сессии: memory_write пишет на диск, и новые "
            "значения увидит будущая сессия. Важные факты о работе и предпочтения "
            "владельца сохраняй через memory_write; прежде чем писать — прочитай "
            "memory_read и сохрани всё ценное из старого содержимого.",
        ]
    )
