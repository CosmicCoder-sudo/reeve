"""The image_generate tool: the agent draws on demand.

Registered only when image generation is configured (like terminal and
text_to_speech); the file lands in the working folder (workdir/images/),
so the deliverable mode ships it as a native attachment with zero extra
plumbing — Telegram renders it inline as a photo.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from reeve.gateways import images as images_module
from reeve.tools.registry import Tool, json_object_schema


def build_images_tool(images_config, settings) -> Tool | None:
    if not (images_config.command.strip() or images_config.provider):
        return None

    def run(args: dict[str, Any], workdir: Path) -> str:
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return "Ошибка: запрос для генерации пуст."
        out_dir = workdir / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        out_file = out_dir / f"image-{digest}.img"
        try:
            path = images_module.generate(
                images_config,
                settings.base_url,
                __import__("os").environ.get(images_config.api_key_var, ""),
                prompt,
                out_file,
            )
        except (RuntimeError, ValueError) as exc:
            return f"Ошибка: {exc}"
        final = path.with_suffix(images_module.sniff_suffix(path))
        path.rename(final)
        return (
            f"Готово: изображение {final} ({final.stat().st_size} байт). "
            "Упомяните абсолютный путь в ответе — оно уйдёт владельцу вложением."
        )

    def approval(args: dict[str, Any], workdir: Path):
        return None  # a file inside the working folder — free by policy

    return Tool(
        name="image_generate",
        description=(
            "Сгенерировать изображение по текстовому запросу; файл падает "
            "в рабочую папку (images/). Движок генерации настроен владельцем. "
            "Запрос короткий и конкретный — качество выше."
        ),
        parameters=json_object_schema(
            {"prompt": {"type": "string", "description": "Что нарисовать: конкретный текстовый запрос"}},
            ["prompt"],
        ),
        approval=approval,
        run=run,
    )
