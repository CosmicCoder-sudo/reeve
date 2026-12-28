"""The `load_skill` tool: on-demand access to full skill instructions.

Progressive disclosure — the system prompt carries only the index
(name — short description); this tool returns the full SKILL.md body or
a specific file inside the skill folder (`reference/...`, `scripts/...`).
Reading the owner's configured skill packs is a free action class: they
were connected by the owner explicitly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.skills.loader import SkillsIndex
from reeve.tools.files import MAX_FILE_BYTES, is_probably_binary
from reeve.tools.registry import Tool, json_object_schema


def build_load_skill_tool(index: SkillsIndex) -> Tool:
    """Build the tool bound to a loaded skills index."""

    def run(args: dict[str, Any], workdir: Path) -> str:
        name = str(args["name"])
        skill = index.get(name)
        if skill is None:
            known = ", ".join(index.names()) or "нет"
            return f"Ошибка: навык «{name}» не найден. Доступны: {known}."
        # Usage telemetry for the curator: a load keeps the skill alive.
        from reeve.skills.curator import stamp_usage

        stamp_usage(skill.dir, used=True)
        header = f"[Папка навыка: {skill.dir}]"
        raw_file = str(args.get("file") or "").strip()
        if not raw_file:
            return f"{header}\n\n{skill.body}"
        target = (skill.dir / raw_file).resolve(strict=False)
        try:
            target.relative_to(skill.dir)
        except ValueError:
            return f"Ошибка: путь «{raw_file}» выходит за пределы папки навыка «{skill.name}\"."
        if not target.is_file():
            return f"Ошибка: в навыке «{skill.name}\" нет файла {raw_file}."
        if target.stat().st_size > MAX_FILE_BYTES:
            return f"Ошибка: файл слишком большой ({target.stat().st_size} байт): {raw_file}."
        try:
            with target.open("rb") as handle:
                if is_probably_binary(handle.read(8192)):
                    return f"Ошибка: файл не является текстовым: {raw_file}."
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            return f"Ошибка: файл не удалось прочитать как текст: {raw_file}."
        return f"{header}\n[Файл: {raw_file}]\n\n{content}"

    return Tool(
        name="load_skill",
        description=(
            "Загрузить полные инструкции навыка по имени из индекса навыков. "
            'Дополнительные файлы навыка — load_skill(name, file="reference/x.md") '
            'или file="scripts/x.py". Python-скрипты навыка запускаются через '
            "run_skill_script — после чтения инструкций вызывайте его, а не "
            "просите владельца выполнить команду вручную."
        ),
        parameters=json_object_schema(
            {
                "name": {"type": "string", "description": "Имя навыка из индекса в системном промпте"},
                "file": {"type": "string", "description": "Файл внутри папки навыка (относительный путь), необязательно"},
            },
            ["name"],
        ),
        approval=lambda args, workdir: None,  # owner-configured skill packs: free to read
        run=run,
    )
