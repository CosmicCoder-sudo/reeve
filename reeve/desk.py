"""Desktop-support backends: file browsing, file preview, git review.

These feed the desktop side panel — the owner looking at their own working
folder. They are read-only UI data sources, not agent tools: the approval
guard governs the model's actions, and here the human is the one acting.
Every path is still confined to the working folder — traversal and
symlinks pointing outside are refused, reusing the file-tool helpers so
the scoping rules stay in one place.
"""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

from reeve.tools.files import (
    SKIP_DIRS,
    _human_size,
    _is_inside,
    _resolve,
    is_probably_binary,
)

# Preview limits: big enough for real files, small enough for JSON over IPC.
TEXT_READ_LIMIT = 512 * 1024
MEDIA_READ_LIMIT = 20 * 1024 * 1024
DIFF_LIMIT = 300 * 1024

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def files_list(workdir: str | Path, path: str = "") -> dict:
    """One directory level of the working folder, structured for the UI.

    Symlinks leading outside are skipped; directories come first, both
    groups alphabetical. Service dirs (SKIP_DIRS) ride along flagged
    (`service: true`) — hiding them is the UI's call, not the server's.
    """
    base = _base(workdir)
    target = _confined(base, path)
    if not target.is_dir():
        raise ValueError(f"«{path or '.'}» — не папка")
    entries: list[dict] = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if item.is_symlink() and not _is_inside(base, item.resolve(strict=False)):
            continue  # a link pointing outside the working folder
        if item.is_dir():
            entries.append({
                "name": item.name,
                "is_dir": True,
                "size": "",
                # Служебная папка: панель прячет её по умолчанию и
                # возвращает переключателем — сервер больше не решает за
                # владельца, показывать ли ему .git.
                "service": item.name in SKIP_DIRS,
            })
            continue
        try:
            size = item.stat().st_size
        except OSError:
            continue  # vanished between iterdir and stat
        entries.append({"name": item.name, "is_dir": False, "size": _human_size(size)})
    relative = target.relative_to(base).as_posix()
    return {"path": "" if relative == "." else relative, "entries": entries}


def files_read(workdir: str | Path, path: str) -> dict:
    """Preview payload for one file: text, image or pdf (media as base64)."""
    base = _base(workdir)
    target = _confined(base, path)
    if not target.is_file():
        raise ValueError(f"«{path}» — не файл")
    size = target.stat().st_size
    suffix = target.suffix.lower()
    if suffix == ".pdf":
        return {"kind": "pdf", "content": _media(target, size), "size": size, "truncated": False}
    if suffix in _IMAGE_MIME:
        return {
            "kind": "image",
            "mime": _IMAGE_MIME[suffix],
            "content": _media(target, size),
            "size": size,
            "truncated": False,
        }
    with target.open("rb") as handle:
        raw = handle.read(TEXT_READ_LIMIT + 1)
    if is_probably_binary(raw[:4096]):
        raise ValueError(f"«{path}» — бинарный файл, предпросмотра нет (откройте системно)")
    truncated = len(raw) > TEXT_READ_LIMIT
    text = raw[:TEXT_READ_LIMIT].decode("utf-8", errors="replace")
    return {"kind": "text", "content": text, "size": size, "truncated": truncated}


def review_diff(workdir: str | Path) -> dict:
    """git status + diff of the working folder, for the review panel."""
    base = _base(workdir)
    def run(*args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                # quotePath=false: Cyrillic file names stay readable, not \xxx octal
                ["git", "-C", str(base), "-c", "core.quotePath=false", *args],
                capture_output=True,
                timeout=20,
                check=False,
            )
        except FileNotFoundError as exc:  # git not installed
            raise ValueError("git не найден — ревью недоступно") from exc

    probe = run("rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0:
        return {"is_git": False, "message": "Это не git-репозиторий — ревью недоступно."}
    status: list[dict] = []
    for line in run("status", "--porcelain=v1").stdout.decode("utf-8", errors="replace").splitlines():
        if len(line) >= 4:
            status.append({"xy": line[:2], "path": line[3:]})
    raw_diff = run("diff", "--no-color", "HEAD").stdout
    truncated = len(raw_diff) > DIFF_LIMIT
    diff = raw_diff[:DIFF_LIMIT].decode("utf-8", errors="replace")
    return {"is_git": True, "status": status, "diff": diff, "truncated": truncated}


# ---------------------------------------------------------------- internals

def _base(workdir: str | Path) -> Path:
    base = Path(workdir).expanduser().resolve()
    if not base.is_dir():
        raise ValueError(f"Рабочая папка не найдена: {base}")
    return base


def _confined(base: Path, raw_path: str) -> Path:
    """Resolve a UI-supplied path inside the working folder; refuse escapes."""
    target = _resolve(base, raw_path or ".")
    if not _is_inside(base, target):
        raise ValueError("Путь вне рабочей папки — доступ запрещён")
    return target


def _media(target: Path, size: int) -> str:
    if size > MEDIA_READ_LIMIT:
        raise ValueError("Файл больше 20 МБ — предпросмотра нет (откройте системно)")
    return base64.b64encode(target.read_bytes()).decode("ascii")
