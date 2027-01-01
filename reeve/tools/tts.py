"""The text_to_speech tool: the agent makes a voice file on demand.

Registered only when TTS is configured (like terminal) — a tool that
could only refuse honestly is noise in the model's toolset. The audio
lands in the working folder (workdir/tts/), so the deliverable mode
ships it as a native attachment with zero extra plumbing: the agent
says «скажу голосом», the tool makes the file, the gateway uploads it.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from reeve.gateways import tts as tts_module
from reeve.tools.registry import Tool, json_object_schema


def build_tts_tool(tts_config, settings) -> Tool | None:
    """The tool bound to the owner's TTS config; None = TTS is off."""
    if not (tts_config.command.strip() or tts_config.provider):
        return None

    def run(args: dict[str, Any], workdir: Path) -> str:
        text = str(args.get("text", "")).strip()
        if not text:
            return "Ошибка: текст для озвучки пуст."
        out_dir = workdir / "tts"
        out_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        out_file = out_dir / f"voice-{digest}.audio"
        try:
            path = tts_module.synthesize(
                tts_config, settings.base_url, settings.api_key, text, out_file
            )
        except (RuntimeError, ValueError) as exc:
            return f"Ошибка: {exc}"
        suffix = ".ogg" if tts_module.is_ogg(path) else ".mp3"
        final = path.with_suffix(suffix)
        path.rename(final)
        return (
            f"Готово: аудиофайл {final} ({final.stat().st_size} байт). "
            "Упомяните абсолютный путь в ответе — он уйдёт владельцу вложением."
        )

    def approval(args: dict[str, Any], workdir: Path):
        return None  # a file inside the working folder — free by policy

    return Tool(
        name="text_to_speech",
        description=(
            "Озвучить текст: синтезирует аудиофайл в рабочей папке "
            "(tts/). Голосовой движок настроен владельцем. Короткий текст "
            "озвучивается целиком, длинный — отказ с лимитом."
        ),
        parameters=json_object_schema(
            {"text": {"type": "string", "description": "Текст, который нужно озвучить"}},
            ["text"],
        ),
        approval=approval,
        run=run,
    )
