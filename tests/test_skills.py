"""Tests for the SKILL.md loader and the front-matter parser."""

from __future__ import annotations

from pathlib import Path

from reeve.skills.loader import load_skills, parse_front_matter

SAMPLE = """---
name: call-list
description: >
  Ранжирует топ-5 лидов,
  которым стоит позвонить сегодня.
allowed-tools: Read, WebFetch
metadata:
  author: тандем
  version: "0.2.4"
---

## Шаг 1 — Скан воронки

Открой CRM и выгрузи сделки.
"""

LITERAL_SAMPLE = """---
name: notes
description: |
  Первая строка.
  Вторая строка.
---

Тело навыка.
"""


def write_skill(root: Path, folder: str, text: str) -> Path:
    skill_dir = root / folder
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
    return skill_dir


# ---------------------------------------------------------------- parser

def test_parse_front_matter_full_subset():
    meta, body = parse_front_matter(SAMPLE)
    assert meta["name"] == "call-list"
    # The folded block (>) joins continuation lines with spaces.
    assert meta["description"] == "Ранжирует топ-5 лидов, которым стоит позвонить сегодня."
    assert meta["allowed-tools"] == "Read, WebFetch"
    assert meta["metadata"] == {"author": "тандем", "version": "0.2.4"}
    assert body.startswith("## Шаг 1")


def test_parse_front_matter_literal_block_keeps_newlines():
    meta, _ = parse_front_matter(LITERAL_SAMPLE)
    assert meta["description"] == "Первая строка.\nВторая строка."


def test_parse_front_matter_absent_returns_text():
    meta, body = parse_front_matter("Просто текст без блоков.")
    assert meta == {}
    assert body == "Просто текст без блоков."


def test_parse_front_matter_unknown_fields_kept():
    meta, _ = parse_front_matter("---\nname: x\nfuture-field: 1\n---\nтело")
    assert meta["future-field"] == "1"


# ---------------------------------------------------------------- loader

def test_load_skills_parses_name_description_tools(tmp_path):
    write_skill(tmp_path, "call-list", SAMPLE)
    write_skill(tmp_path, "notes", LITERAL_SAMPLE)
    index = load_skills([tmp_path])
    assert sorted(index.names()) == ["call-list", "notes"]
    skill = index.get("call-list")
    assert skill is not None
    assert skill.allowed_tools == ["Read", "WebFetch"]
    assert skill.version == "0.2.4"
    assert skill.author == "тандем"
    assert "Скан воронки" in skill.body
    assert skill.dir == (tmp_path / "call-list").resolve()


def test_broken_skill_lands_in_errors(tmp_path):
    write_skill(tmp_path, "bad", "---\nname: bad\n---\nнет описания\n")
    (tmp_path / "empty-folder").mkdir()
    (tmp_path / ".hidden").mkdir()
    index = load_skills([tmp_path])
    assert index.loaded == []
    assert "bad" in index.errors
    assert "пустое description" in index.errors["bad"]
    assert "empty-folder" in index.errors  # no SKILL.md
    assert ".hidden" not in index.errors  # hidden folders are skipped


def test_duplicate_names_second_is_error(tmp_path):
    write_skill(tmp_path, "one", SAMPLE)
    other = dict(
        name_line="name: call-list",
    )
    text = SAMPLE.replace("name: call-list", other["name_line"])  # same name, another folder
    write_skill(tmp_path, "two", text)
    index = load_skills([tmp_path])
    assert len(index.loaded) == 1
    assert "two" in index.errors and "дубликат" in index.errors["two"]


def test_missing_base_dir_is_error_not_crash(tmp_path):
    index = load_skills([tmp_path / "нет-такого"])
    assert index.loaded == []
    assert len(index.errors) == 1


def test_index_get_case_insensitive_fallback(tmp_path):
    write_skill(tmp_path, "call-list", SAMPLE)
    index = load_skills([tmp_path])
    assert index.get("Call-List") is not None
    assert index.get("чужой") is None
