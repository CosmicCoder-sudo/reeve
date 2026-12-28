"""Image attachments for the dialog: loading, limits, data-URL conversion.

A vision-capable provider receives images as multipart user content; the
limits here keep one careless screenshot from eating the context budget
or the request body. Format detection sniffs magic bytes — extensions
lie; a wrong or unsupported format is an honest refusal to the caller,
never a half-parsed payload.

Grayscale PNGs are normalized to RGB on the way in: several provider
decoders reject the grayscale color type outright ("invalid image") —
scanned documents and faxes are exactly that. The conversion is
stdlib-only (zlib + the PNG filter specs) and keeps an unusable-as-is
image from dying at the provider.
"""

from __future__ import annotations

import base64
import binascii
import struct
import zlib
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

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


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


# ---------------------------------------------------------------- PNG utils

def _png_chunks(raw: bytes) -> list[tuple[bytes, bytes]]:
    """(type, data) of every chunk after the signature."""
    chunks = []
    pos = 8
    while pos + 8 <= len(raw):
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        kind = raw[pos + 4:pos + 8]
        data = raw[pos + 8:pos + 8 + length]
        chunks.append((kind, data))
        pos += 12 + length
        if kind == b"IEND":
            break
    return chunks


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter(rows: list[bytes], bpp: int, width: int) -> list[bytes]:
    """Reverse the five PNG row filters (specs, not heuristics)."""
    out = []
    previous = bytearray(width)
    for row in rows:
        ftype = row[0]
        data = bytearray(row[1:])
        for i in range(len(data)):
            a = data[i - bpp] if i >= bpp else 0
            b = previous[i]
            c = previous[i - bpp] if i >= bpp else 0
            if ftype == 1:
                data[i] = (data[i] + a) & 0xFF
            elif ftype == 2:
                data[i] = (data[i] + b) & 0xFF
            elif ftype == 3:
                data[i] = (data[i] + (a + b) // 2) & 0xFF
            elif ftype == 4:
                data[i] = (data[i] + _paeth(a, b, c)) & 0xFF
        out.append(bytes(data))
        previous = data
    return out


def normalize_grayscale_png(raw: bytes) -> bytes:
    """A grayscale PNG re-encoded as RGB; the bytes pass through unchanged
    when no conversion is needed (or possible).

    Provider decoders reject the grayscale color type (0 and 4) — scanned
    documents travel as exactly that. Handles 8- and 16-bit depth, all five
    row filters, alpha composed over white; interlaced and palette files are
    left as they are (rare in this niche, and honest passthrough beats a
    half-guessed transform).
    """
    if not raw.startswith(_PNG_SIG):
        return raw
    chunks = _png_chunks(raw)
    header = next((data for kind, data in chunks if kind == b"IHDR"), None)
    if header is None or len(header) < 6:
        return raw
    width, height, depth, color = struct.unpack(">IIBB", header[:10])
    interlaced = header[12] != 0  # IHDR: w(4) h(4) depth(1) color(1) comp(1) filter(1) interlace(1)
    if color not in (0, 4) or interlaced or (depth not in (8, 16)):
        return raw  # palette, bit depths below 8, Adam7 — not this fight
    idat = b"".join(data for kind, data in chunks if kind == b"IDAT")
    try:
        flat = zlib.decompress(idat)
    except zlib.error:
        return raw
    channels = 2 if color == 4 else 1
    bytes_per_pixel = channels * (depth // 8)
    stride = width * bytes_per_pixel
    rows = [flat[i:i + 1 + stride] for i in range(0, len(flat), 1 + stride)]
    if len(rows) != height or any(len(row) != 1 + stride for row in rows):
        return raw
    rows = _unfilter(rows, bytes_per_pixel, stride)

    out_rows = []
    for row in rows:
        line = bytearray()
        for x in range(width):
            if color == 4:  # gray + alpha: composite over white
                if depth == 16:
                    gray, alpha = row[x * 4], row[x * 4 + 2]
                else:
                    gray, alpha = row[x * 2], row[x * 2 + 1]
                line += bytes(
                    (255 - alpha) * 255 // 255 + alpha * gray // 255 for _ in range(3)
                )
            else:  # plain gray
                gray = row[x * 2] if depth == 16 else row[x]
                line += bytes((gray, gray, gray))
        out_rows.append(b"\x00" + bytes(line))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    body = b"".join(
        [_chunk(b"IHDR", ihdr)]
        + [_chunk(b"IDAT", zlib.compress(b"".join(out_rows), 6))]
        + [_chunk(b"IEND", b"")]
    )
    return _PNG_SIG + body


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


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
    if media_type == "image/png":
        raw = normalize_grayscale_png(raw)  # provider decoders reject grayscale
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
    if media_type == "image/png":
        raw = normalize_grayscale_png(raw)
        body = base64.b64encode(raw).decode("ascii")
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
