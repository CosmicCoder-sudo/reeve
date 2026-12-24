"""Vision: image understanding through a vision-capable model.

A text-only main model refuses multipart content with a 400; when a
vision model is configured ([vision]), refused attachments are
DESCRIBED by it and the descriptions ride into the turn as text. The
`vision_analyze` tool lets the model look at files on demand with the
same helper. No capability flags: the main API's own rejection is the
trigger, and without [vision] the old honest strip stays.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reeve.approval import ApprovalNeed
from reeve.providers.base import ChatMessage, ImagePart, ProviderResponse, Usage
from reeve.tools.registry import Tool, json_object_schema

_DESCRIBE_PROMPT = (
    "Ты — глаза текстовой модели. Опиши картинку максимально конкретно: "
    "что изображено, текст на картинке (дословно), числа, имена, интерфейсы. "
    "Без вступлений — только содержание.\n\nВопрос пользователя (ответь на него "
    "в описании, если он виден в картинке): {question}"
)
_MAX_DESCRIPTION_CHARS = 2000
_MAX_TOOL_PATH_CHARS = 2000


def vision_ready(settings: Any) -> bool:
    """Is a vision model configured ([vision] model + a usable key)?"""
    cfg = getattr(settings.config, "vision", None)
    return bool(cfg is not None and cfg.model and settings.vision_api_key)


def vision_describer(settings: Any) -> Any:
    """The loop's describer closure: (images, question) →
    ([descriptions], Usage, calls) | None; None when unconfigured."""
    if not vision_ready(settings):
        return None

    def describe(images: list[ImagePart], question: str):
        return describe_images(settings, images, question)

    return describe


def _vision_provider(settings: Any) -> Any:
    from reeve.providers.openai_compat import OpenAICompatProvider

    cfg = settings.config.vision
    return OpenAICompatProvider(
        base_url=cfg.base_url or settings.base_url,
        api_key=settings.vision_api_key,
        model=cfg.model,
        provider_name="vision",
    )


def describe_images(
    settings: Any, images: list[ImagePart], question: str
) -> tuple[list[str], Usage, int] | None:
    """Describe attachments with the vision model: ([descriptions], usage,
    calls) — or None when no vision model is configured (the caller keeps
    the plain strip). A failed description degrades to a named miss, the
    turn never dies because the eyes failed."""
    if not vision_ready(settings) or not images:
        return None
    provider = _vision_provider(settings)
    question = (question or "").strip()[:500]
    descriptions: list[str] = []
    usage = Usage()
    calls = 0
    for index, image in enumerate(images, start=1):
        try:
            response: ProviderResponse = provider.complete(
                [ChatMessage(role="user",
                             content=_DESCRIBE_PROMPT.format(question=question or "(без вопроса)"),
                             images=[image])]
            )
        except Exception as exc:  # noqa: BLE001 — eyes fail, the turn must not
            descriptions.append(f"[Картинка {index}: описание не удалось ({exc.__class__.__name__})]")
            continue
        calls += 1
        if response.usage is not None:
            usage.add(response.usage)
        text = (response.message.content or "").strip()[:_MAX_DESCRIPTION_CHARS]
        descriptions.append(f"[Картинка {index}: {text or 'описание пустое'}]")
    return descriptions, usage, calls


# ------------------------------------------------------------------ the tool

def build_vision_analyze_tool(settings: Any) -> Tool:
    """`vision_analyze(path, question?)`: the model looks at a file with
    the vision model. Same path policy as read_file: inside the workdir
    is free, outside goes through the guard."""

    from reeve.core.images import ImageError, load_image_part

    def run(args: dict[str, Any], workdir: Path) -> str:
        if not vision_ready(settings):
            return ("Ошибка: vision-модель не настроена — задайте [vision] model "
                    "в config.toml (и ключ, если он отличается от основного).")
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return "Ошибка: укажите path картинки."
        question = str(args.get("question", "")).strip()[:500]
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = workdir / candidate
        try:
            image = load_image_part(candidate)
        except ImageError as exc:
            return f"Ошибка: {exc}"
        result = describe_images(settings, [image], question)
        if result is None:
            return ("Ошибка: vision-модель не настроена — задайте [vision] model "
                    "в config.toml.")
        descriptions, _usage, _calls = result
        text = descriptions[0]
        prefix = "[Картинка 1: "
        if text.startswith(prefix) and text.endswith("]"):
            text = text[len(prefix):-1]
        return text

    def approval(args: dict[str, Any], workdir: Path) -> ApprovalNeed | None:
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return None
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = workdir / candidate
        try:
            candidate.resolve().relative_to(workdir)
        except ValueError:
            return ApprovalNeed(
                title="Чтение картинки вне рабочей папки",
                description=f"vision_analyze {candidate}",
            )
        return None

    return Tool(
        name="vision_analyze",
        description=(
            "Посмотреть на картинку глазами vision-модели: путь к файлу и "
            "необязательный вопрос. Внутри рабочей папки — свободно, снаружи — "
            "через подтверждение."
        ),
        parameters=json_object_schema(
            {
                "path": {"type": "string", "description": "Путь к файлу картинки"},
                "question": {"type": "string", "description": "Что узнать с картинки (необязательно)"},
            },
            required=["path"],
        ),
        approval=approval,
        run=run,
    )
