"""Image attachments for the dialog: loading, limits, data-URL conversion.

A vision-capable provider receives images as multipart user content; the
limits here keep one careless screenshot from eating the context budget
or the request body. Format detection sniffs magic bytes — extensions
lie; a wrong or unsupported format is an honest refusal to the caller,
never a half-parsed payload.
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path

from reeve.providers.base import ImagePart

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 МБ на картинку после декодирования
MAX_IMAGES_PER_TURN = 4

# media_type → (magic prefix, extension hint) — sniffing beats extensions.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


class ImageError(ValueError):
    """Отказ на загрузку картинки (размер, формат, количество)."""


def sniff_media_type(raw: bytes) -> str | None:
    """Media type by magic bytes; WEBP is checked by its RIFF box."""
    for prefix, media_type in _MAGIC:
        if raw.startswith(prefix):
            return media_type
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def load_image_part(path: str | Path) -> ImagePart:
    """Read an image file into an ImagePart; ImageError on any violation."""
    path = Path(path).expanduser()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ImageError(f"не удалось прочитать файл ({exc.__class__.__name__})") from exc
    return image_part_from_bytes(raw, source=path.name)


def image_part_from_bytes(raw: bytes, *, source: str = "") -> ImagePart:
    """Validate raw image bytes (already read) into an ImagePart."""
    if not raw:
        raise ImageError(f"файл {source} пустой" if source else "файл пустой")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ImageError(
            f"{'файл ' + source if source else 'картинка'} {len(raw) // 1024} КБ "
            f"превышает лимит {MAX_IMAGE_BYTES // (1024 * 1024)} МБ"
        )
    media_type = sniff_media_type(raw)
    if media_type is None:
        raise ImageError("не похоже на изображение (png/jpeg/webp/gif ждутся)")
    try:
        data = base64.b64encode(raw).decode("ascii")
    except (binascii.Error, ValueError) as exc:
        raise ImageError("не удалось закодировать файл") from exc
    return ImagePart(media_type=media_type, data=data)


def parse_data_url(url: str) -> ImagePart:
    """A `data:image/…;base64,…` URL from the desktop → ImagePart."""
    prefix = "data:"
    if not url.startswith(prefix) or ";base64," not in url:
        raise ImageError("ждётся data-URL вида data:image/png;base64,…")
    head, _, body = url.partition(";base64,")
    media_type = head[len(prefix):]
    if not media_type.startswith("image/"):
        raise ImageError(f"неизображение: {media_type or 'пустой тип'}")
    if media_type not in {mt for _, mt in _MAGIC} | {"image/webp"}:
        raise ImageError(f"формат {media_type} не поддерживается (png/jpeg/webp/gif)")
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageError("битые base64-данные") from exc
    if len(raw) > MAX_IMAGE_BYTES:
        raise ImageError(
            f"картинка {len(raw) // 1024} КБ превышает лимит {MAX_IMAGE_BYTES // (1024 * 1024)} МБ"
        )
    return ImagePart(media_type=media_type, data=body)


def prepare_images(sources: list[str]) -> list[ImagePart]:
    """File paths and data URLs → validated ImageParts (turn-level caps)."""
    if len(sources) > MAX_IMAGES_PER_TURN:
        raise ImageError(
            f"слишком много картинок: {len(sources)} при лимите {MAX_IMAGES_PER_TURN} за ход"
        )
    parts: list[ImagePart] = []
    for source in sources:
        if source.startswith("data:"):
            parts.append(parse_data_url(source))
        else:
            parts.append(load_image_part(source))
    return parts
