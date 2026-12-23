"""The `skill_manage` tool: the model creates skills from what it learned.

The "self-improvement" half of the skills system (the read half is
`load_skill`): after a hard-won procedure the model can save it as a
SKILL.md folder, and future sessions pick it up from the index. Writing
inside the working folder is already a free action class, so no new
guard surface appears — but the content goes through the same injection
scan as memory: a skill body is frozen into future system prompts, so
override phrases must not land there. The current session keeps its
frozen index (prompt-cache stability): the new skill is visible to the
next session, and to this one only via read_file.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from reeve.tools.files import _human_size
from reeve.tools.memory import scan_memory_injection
from reeve.tools.registry import Tool, json_object_schema

MAX_SKILL_BYTES = 100_000
MAX_DESCRIPTION_CHARS = 200
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


def build_skill_manage_tool(skills_root: Path) -> Tool:
    """A tool bound to the working folder's skills directory."""

    def run(args: dict[str, Any], workdir: Path) -> str:
        del workdir  # the skills root is bound at registration time
        name = str(args.get("name", "")).strip()
        description = " ".join(str(args.get("description", "")).split())
        body = str(args.get("content", "")).strip()
        if not _SKILL_NAME_RE.match(name):
            return (
                "Ошибка: имя навыка должно быть kebab-case из латиницы и цифр "
                "(2–64 знака, начинается с буквы или цифры), например «invoice-chase»."
            )
        folder = skills_root / name
        if folder.exists():
            return (
                f"Ошибка: навык «{name}» уже существует ({folder}). Прочитайте его SKILL.md "
                "и обновите через edit_file — затирать целиком не нужно."
            )
        if not description:
            return "Ошибка: пустое description — это то, что видит модель в индексе; без него навык не найдут."
        if len(description) > MAX_DESCRIPTION_CHARS:
            return f"Ошибка: description слишком длинный ({len(description)} знаков, лимит {MAX_DESCRIPTION_CHARS}) — это строка индекса, держите её короткой."
        data = f"---\nname: {name}\ndescription: >-\n  {description}\n---\n\n{body}\n".encode("utf-8")
        if len(data) > MAX_SKILL_BYTES:
            return f"Ошибка: слишком большой объём ({_human_size(len(data))}, лимит {_human_size(MAX_SKILL_BYTES)})."
        suspicious = scan_memory_injection(body) or scan_memory_injection(description)
        if suspicious:
            return (
                "Ошибка: содержимое отклонено — похоже на внедрение инструкций "
                f"({', '.join(suspicious)}). Текст навыка попадает в системный промпт "
                "будущих сессий: командные фразы модели в нём недопустимы. "
                "Запишите процедуру своими словами, без переопределения поведения."
            )
        from reeve.skills.trust import scan_text

        report = scan_text(data.decode("utf-8"))
        if report.verdict == "dangerous":
            return (
                "Ошибка: проверка доверия нашла опасное содержимое — навык не записан:\n"
                + "\n".join(f"  {f.as_line()}" for f in report.findings[:6])
                + "\nУберите опасные команды и попробуйте снова; владелец всё равно "
                "увидит вердикт в reeve skills list."
            )
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_bytes(data)
        # Provenance: the curator may only auto-archive agent-created
        # skills knowingly; the flag is stamped at creation, not inferred.
        from reeve.skills.curator import stamp_usage

        stamp_usage(folder, created_by="agent")
        return (
            f"Навык «{name}» создан: {folder / 'SKILL.md'}. В индекс системного промпта "
            "он попадёт со следующей сессии (индекс заморожен на сессию ради кэша промпта); "
            "в текущей сессии прочитать его можно через read_file по пути выше. "
            "Обновления — через edit_file, файлы-справки — в подпапках reference/ и scripts/."
        )

    return Tool(
        name="skill_manage",
        description=(
            "Создать навык: name (kebab-case), description (короткая строка для индекса, "
            "формула «что делает + когда применять») и content — markdown-инструкция "
            "процедуры. Навык переживает сессии и попадает в индекс будущих сессий. "
            "Сохраняйте навык после отработанной нетривиальной процедуры, которая "
            "повторится: порядок шагов, форматы, где смотреть. Правки существующего "
            "навыка — через edit_file по пути его папки (load_skill показывает путь)."
        ),
        parameters=json_object_schema(
            {
                "name": {"type": "string", "description": "Имя навыка: kebab-case латиницей, например «tax-calendar»"},
                "description": {"type": "string", "description": "Короткая строка для индекса (до 200 знаков): что делает и когда применять"},
                "content": {"type": "string", "description": "Markdown-тело навыка: сама процедура"},
            },
            ["name", "description", "content"],
        ),
        # Writing inside the working folder is already a free action class;
        # the injection scan above is the content gate, the guard stays intact.
        approval=lambda args, workdir: None,
        run=run,
    )
