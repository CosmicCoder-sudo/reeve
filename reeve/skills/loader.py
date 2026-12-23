"""Skills: SKILL.md folder loader (the agentskills.io open format).

A skill is a folder with SKILL.md (front-matter + instructions body) and
optional `scripts/` / `reference/` subfolders. The loader parses the
simple front-matter subset actually used by the format — no YAML library —
and tolerates broken skills: a bad one lands in `errors`, never crashes
the load.

Progressive disclosure: only the index (name — short description) goes
into the system prompt; the model loads full instructions on demand via
the `load_skill` tool (see tool.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_FRONT_MATTER_DELIM = re.compile(r"^---\s*$")
_BLOCK_MARKERS = {">", ">-", "|", "|-", "|+"}


@dataclass(frozen=True)
class Skill:
    """One loaded skill folder."""

    name: str
    description: str
    dir: Path
    skill_md: Path
    body: str
    allowed_tools: list[str] = field(default_factory=list)
    version: str | None = None
    author: str | None = None
    # Trust scan verdict (safe | caution) and the finding lines; a
    # dangerous verdict never becomes a Skill — it lands in errors.
    trust: str = "safe"
    findings: tuple[str, ...] = field(default_factory=tuple)
    # Curator telemetry: a skill unused for the stale window. Cosmetic —
    # the index shows a mark, the curator may later archive it.
    stale: bool = False


@dataclass
class SkillsIndex:
    """Result of loading skill folders: the good, the bad, nothing fatal."""

    loaded: list[Skill] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)  # folder name → reason

    def get(self, name: str) -> Skill | None:
        """Exact match first, case-insensitive fallback second."""
        for skill in self.loaded:
            if skill.name == name:
                return skill
        lowered = name.lower()
        for skill in self.loaded:
            if skill.name.lower() == lowered:
                return skill
        return None

    def names(self) -> list[str]:
        return [skill.name for skill in self.loaded]


def parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Split a SKILL.md into (front-matter dict, body).

    Supports the subset the format uses: `key: value` scalars, `key: >` /
    `key: |-` folded or literal blocks (indented continuation lines), and
    one nesting level for `metadata:`-style maps. Unknown keys are kept
    as-is. Returns ({}, full text) when there is no front-matter block.
    """
    lines = text.splitlines()
    if not lines or not _FRONT_MATTER_DELIM.match(lines[0]):
        return {}, text
    end = None
    for i in range(1, len(lines)):
        if _FRONT_MATTER_DELIM.match(lines[i]):
            end = i
            break
    if end is None:
        return {}, text

    meta: dict[str, Any] = {}
    current_key: str | None = None
    block_mode: str | None = None  # "folded" or "literal"
    block_lines: list[str] = []
    nested_key: str | None = None

    def flush_block() -> None:
        nonlocal current_key, block_mode, block_lines
        if current_key is None or block_mode is None:
            return
        if block_mode == "literal":
            value = "\n".join(block_lines)
        else:
            value = " ".join(block_lines)
        meta[current_key] = value.strip()
        current_key, block_mode, block_lines = None, None, []

    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indented = line[0] in (" ", "\t")
        if block_mode is not None:
            if indented:
                block_lines.append(stripped)
                continue
            flush_block()  # a non-indented line ends the block
        if ":" not in stripped:
            continue
        key, _, raw_value = stripped.partition(":")
        key = key.strip()
        raw_value = raw_value.strip()
        if raw_value in _BLOCK_MARKERS:
            flush_block()
            current_key, block_mode, block_lines = key, ("literal" if raw_value.startswith("|") else "folded"), []
            continue
        if raw_value == "":
            flush_block()
            current_key = None
            nested_key = key
            meta.setdefault(key, {})
            continue
        if nested_key is not None and indented:
            bucket = meta.setdefault(nested_key, {})
            if isinstance(bucket, dict):
                bucket[key] = _strip_quotes(raw_value)
                continue
        nested_key = None
        meta[key] = _strip_quotes(raw_value)

    flush_block()
    body = "\n".join(lines[end + 1 :]).lstrip("\n")
    return meta, body


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def load_skills(
    paths: list[Path] | tuple[Path, ...],
    *,
    allow: list[str] | None = None,
    block: list[str] | None = None,
) -> SkillsIndex:
    """Scan each path's subfolders for SKILL.md and load what can be loaded.

    The trust scan gates loading: a `dangerous` verdict refuses the skill
    (by name: the owner's `allow` list overrides), `caution` loads with
    the findings attached, and `block` refuses unconditionally.
    """
    index = SkillsIndex()
    seen: dict[str, str] = {}
    allow_names = {name.strip() for name in (allow or []) if name.strip()}
    block_names = {name.strip() for name in (block or []) if name.strip()}
    for base in paths:
        base = Path(base).expanduser()
        if not base.is_dir():
            index.errors[base.name or str(base)] = f"каталог навыков не найден: {base}"
            continue
        for folder in sorted(base.iterdir()):
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            _load_one(folder, index, seen, allow_names, block_names)
    return index


def _load_one(
    folder: Path,
    index: SkillsIndex,
    seen: dict[str, str],
    allow_names: set[str],
    block_names: set[str],
) -> None:
    skill_md = folder / "SKILL.md"
    try:
        if not skill_md.is_file():
            raise ValueError("нет SKILL.md")
        raw = skill_md.read_text(encoding="utf-8")
        meta, body = parse_front_matter(raw)
        name = str(meta.get("name") or folder.name).strip()
        description = str(meta.get("description") or "").strip()
        if not description:
            raise ValueError("пустое description в front-matter")
        if name in seen:
            raise ValueError(f"дубликат имени навыка «{name}» (уже загружен из {seen[name]})")
        from reeve.skills.trust import scan_skill

        report = scan_skill(folder.resolve())
        if name in block_names:
            raise ValueError(f"навык в списке block владельца ({report.verdict})")
        nested = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        allowed = [
            item.strip()
            for item in str(meta.get("allowed-tools") or "").split(",")
            if item.strip()
        ]
        trust = report.verdict
        finding_lines = tuple(f.as_line() for f in report.findings)
        if trust == "dangerous":
            if name not in allow_names:
                raise ValueError(
                    "проверка доверия: опасное содержимое — навык не загружен. "
                    f"Детали: {report.summary()}. Если владелец проверил его лично, "
                    "он может добавить имя в [skills] allow в config.toml."
                )
            trust = "caution"  # explicitly reviewed by the owner: load marked
        from reeve.skills.curator import read_usage

        skill = Skill(
            name=name,
            description=re.sub(r"\s+", " ", description),
            dir=folder.resolve(),
            skill_md=skill_md.resolve(),
            body=body,
            allowed_tools=allowed,
            version=str(nested.get("version")) if nested.get("version") else None,
            author=str(nested.get("author")) if nested.get("author") else None,
            trust=trust,
            findings=finding_lines,
            stale=bool(read_usage(folder.resolve()).get("stale")),
        )
        index.loaded.append(skill)
        seen[name] = str(folder)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        index.errors[folder.name] = str(exc)
