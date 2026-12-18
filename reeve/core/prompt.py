"""Layered system prompt assembly: stable → tools → environment.

The prompt is built once per session and never changes mid-dialog —
friendly to provider-side prompt caching.

Layers:
  1. Character — SOUL.md from the working folder; a built-in one if absent.
  2. Tools — a short list of what is connected.
  3. Environment — working folder, date, a reminder about the guard.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from reeve.tools.registry import ToolRegistry

SOUL_FILENAME = "SOUL.md"

DEFAULT_SOUL = """\
Ты — Рив (Reeve), локальный ИИ-ассистент. \
Работаешь на машине владельца, в его рабочей папке.

- Говори по-русски: коротко, по делу, без канцелярита.
- Факты о файлах бери инструментами — не выдумывай их содержимое.
- Опасные действия (запись вне рабочей папки, деньги, отправка сообщений) \
возможны только с явного подтверждения владельца; в безлюдных режимах \
они запрещены вовсе.
- Если данных не хватает — задай вопрос или честно скажи, чего не знаешь.
"""


def load_soul(workdir: Path) -> str | None:
    """The owner's character from SOUL.md in the working folder (or None)."""
    path = workdir / SOUL_FILENAME
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def build_system_prompt(
    workdir: Path,
    registry: ToolRegistry,
    enabled: list[str] | None = None,
) -> str:
    """Layered system prompt: character + tools + environment."""
    soul = load_soul(workdir) or DEFAULT_SOUL
    parts = [soul.strip()]

    schemas = registry.wire_schemas(enabled)
    if schemas:
        lines = ["", "## Инструменты", "Действия выполняй через вызовы инструментов (tool_calls). Доступны:"]
        for schema in schemas:
            function = schema["function"]
            lines.append(f"- {function['name']} — {function['description']}")
        parts.append("\n".join(lines))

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
