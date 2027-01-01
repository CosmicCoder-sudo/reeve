"""Deliverable mode: generated files leave as native attachments.

The agent mentions an absolute path of a file it just produced; the
gateway picks the path out of the reply text, uploads the file
natively (photo for images, document otherwise) and leaves a clean
«📎 имя» mention in the text. A failed upload keeps the raw path in
the text — the owner still gets the file by copying it, nothing is
silently dropped.

Tokenization limit: a path containing spaces is never picked — the
path simply stays in the text. Recognition is content-based where it
matters: image vs document is decided by magic bytes, not extension.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# Telegram's own limits, kept one step below the documented caps.
MAX_DOCUMENT_BYTES = 45_000_000
MAX_PHOTO_BYTES = 9_000_000
MAX_DELIVERABLES = 5

# Image formats Telegram renders inline; decided by magic bytes.
_IMAGE_MAGICS: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
    (b"RIFF", "webp"),
)

# A candidate path token: absolute or ~-expanded, space-free. Trailing
# punctuation and closing brackets/quotes are stripped by the scanner.
_PATH_TOKEN = re.compile(r"(?<![\w~])(/[^\s«»“”\"'<>]+|~/[^\s«»“”\"'<>]+)")


@dataclass(frozen=True)
class Deliverable:
    """One file to upload: its raw token in the text and its kind."""

    raw: str
    path: Path
    kind: str  # "photo" | "document"
    mention: str

    @property
    def name(self) -> str:
        return self.path.name


def _image_kind(path: Path) -> str | None:
    """PNG/JPEG/GIF/WEBP by magic bytes — extension is never trusted."""
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError:
        return None
    for magic, kind in _IMAGE_MAGICS:
        if head.startswith(magic) and (magic != b"RIFF" or head[8:12] == b"WEBP"):
            return kind
    return None


def _candidate(raw: str) -> str:
    """Strip the punctuation that is part of the sentence, not the path."""
    return raw.rstrip(".,;:!?)]»\"'…")


def scan(text: str) -> list[Deliverable]:
    """Existing, size-checked files mentioned as absolute paths."""
    seen: set[str] = set()
    deliverables: list[Deliverable] = []
    for match in _PATH_TOKEN.finditer(text):
        raw = _candidate(match.group(1))
        if not raw or raw in seen:
            continue
        path = Path(raw).expanduser()
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError:
            continue
        if size > MAX_DOCUMENT_BYTES:
            continue  # too big for the wire — the path stays in the text
        seen.add(raw)
        kind = "document"
        if size <= MAX_PHOTO_BYTES and _image_kind(path) is not None:
            kind = "photo"
        deliverables.append(Deliverable(raw=raw, path=path, kind=kind, mention=f"📎 {path.name}"))
        if len(deliverables) >= MAX_DELIVERABLES:
            break
    return deliverables


def clean(text: str, deliverables: list[Deliverable]) -> str:
    """Replace every occurrence of a shipped path with its mention."""
    for deliverable in deliverables:
        text = text.replace(deliverable.raw, deliverable.mention)
    return text
