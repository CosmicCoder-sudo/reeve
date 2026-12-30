"""Grayscale PNG normalization: provider decoders reject the grayscale
color type, and scanned documents travel as exactly that. The attach
path converts gray (± alpha, 8/16-bit, all five row filters) to RGB —
honest passthrough for everything it does not understand."""

from __future__ import annotations

import base64
import struct
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from reeve.core.images import (  # noqa: E402
    image_part_from_bytes,
    normalize_grayscale_png,
)
from reeve.providers.base import ImagePart  # noqa: E402


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def gray_png(pixels, *, depth=8, color=0, ftype=0, interlace=0) -> bytes:
    """A hand-built PNG: `pixels[y][x]` is a gray level or a (gray, alpha) pair.

    `ftype` is honest: the rows are FILTERED on the way in (the way a real
    encoder does it), so the normalizer's unfiltering is actually exercised.
    """
    height, width = len(pixels), len(pixels[0])
    bpp = (2 if color == 4 else 1) * (depth // 8)
    stride = width * bpp
    raw_rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            value = pixels[y][x]
            if color == 0:
                row += struct.pack(">H", value) if depth == 16 else bytes((value,))
            else:
                gray, alpha = value
                row += (struct.pack(">HH", gray, alpha) if depth == 16
                        else bytes((gray, alpha)))
        raw_rows.append(bytes(row))
    rows = []
    previous = bytearray(stride)
    for y, row in enumerate(raw_rows):
        filtered = bytearray(bytes((ftype,)))
        for i in range(stride):
            a = row[i - bpp] if i >= bpp else 0
            b = previous[i]
            c = previous[i - bpp] if i >= bpp else 0
            if ftype == 1:
                filtered.append((row[i] - a) & 0xFF)
            elif ftype == 2:
                filtered.append((row[i] - b) & 0xFF)
            elif ftype == 3:
                filtered.append((row[i] - (a + b) // 2) & 0xFF)
            elif ftype == 4:
                filtered.append((row[i] - _paeth(a, b, c)) & 0xFF)
            else:
                filtered.append(row[i])
        rows.append(bytes(filtered))
        previous = row  # the unfiltered truth: what the decoder reconstructs
    ihdr = struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, interlace)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(b"".join(rows))) + _chunk(b"IEND", b""))


def color_type(png: bytes) -> int:
    return png[25]  # IHDR: w(4) h(4) depth(1) | color type


PIXELS = [[0, 64, 128, 255], [255, 192, 32, 10]]


def _pixels(png: bytes):
    """Decode the normalizer's output (filter-0 rows, RGB): (width, height, rows)."""
    pos, idat = 8, b""
    width = height = None
    while pos + 8 <= len(png):
        ln = struct.unpack(">I", png[pos:pos + 4])[0]
        kind = png[pos + 4:pos + 8]
        data = png[pos + 8:pos + 8 + ln]
        if kind == b"IHDR":
            width, height = struct.unpack(">II", data[:8])
        elif kind == b"IDAT":
            idat += data
        pos += 12 + ln
    flat = zlib.decompress(idat)
    stride = width * 3
    rows = [flat[1 + i * (1 + stride):1 + (i + 1) * (1 + stride) - 1]
            for i in range(height)]
    return width, height, rows


@pytest.mark.parametrize("ftype", [0, 1, 2, 3, 4])
def test_every_row_filter_reverses_into_rgb(ftype):
    out = normalize_grayscale_png(gray_png(PIXELS, ftype=ftype))
    assert color_type(out) == 2
    # The luminance survives the unfilter + replication (decoded, not raw bytes).
    _, _, rows = _pixels(out)
    assert rows[0][3 * 1:3 * 1 + 3] == b"\x40\x40\x40"
    assert rows[1][3 * 3:3 * 3 + 3] == b"\x0a\x0a\x0a"


def test_16bit_depth_folds_to_rgb():
    out = normalize_grayscale_png(gray_png([[30000, 60000]], depth=16))
    assert color_type(out) == 2


def test_gray_alpha_composites_over_white():
    out = normalize_grayscale_png(gray_png([[(50, 255), (200, 0)]], color=4))
    assert color_type(out) == 2
    _, _, rows = _pixels(out)
    assert rows[0][0:3] == b"\x32\x32\x32"  # opaque 50-gray stays 50
    assert rows[0][3:6] == b"\xff\xff\xff"  # alpha 0 → white, not black


def test_rgb_png_passes_through_unchanged():
    import pytest

    fixture = Path("/usr/share/icons/AdwaitaLegacy/48x48/legacy/system-users.png")
    if not fixture.exists():
        pytest.skip("системная иконка Adwaita отсутствует (не Arch)")  # CI: ubuntu
    real = fixture.read_bytes()
    assert normalize_grayscale_png(real) == real


def test_an_interlaced_flag_is_read_from_the_right_offset():
    """Regression: the flag lived at IHDR[6] — a byte of the HEIGHT field, so
    any image wider than 255 px looked 'interlaced' and skipped the fix."""
    wide = gray_png([[10] * 400, [20] * 400], interlace=1)  # Adam7-marked
    assert normalize_grayscale_png(wide) == wide  # honest passthrough
    assert normalize_grayscale_png(gray_png(PIXELS)) != gray_png(PIXELS)  # flat gray converts


def test_image_part_carries_rgb_after_normalization():
    part: ImagePart = image_part_from_bytes(gray_png(PIXELS))
    png = base64.b64decode(part.data)
    assert color_type(png) == 2
    assert part.media_type == "image/png"
