"""Z4: project instruction file joins the system prompt."""

from __future__ import annotations

import sys
from pathlib import Path

from reeve.core.prompt import build_system_prompt, load_project_instructions
from reeve.tools import build_registry


def test_project_file_lands_in_prompt(tmp_path):
    (tmp_path / "AGENTS.md").write_text(
        "# Правила проекта\nВсегда пиши кратко и без маркдаун-таблиц.", encoding="utf-8"
    )
    prompt = build_system_prompt(tmp_path, build_registry())
    assert "## Проект (инструкции из AGENTS.md)" in prompt
    assert "без маркдаун-таблиц" in prompt


def test_agents_md_wins_over_project_md(tmp_path):
    (tmp_path / "AGENTS.md").write_text("из AGENTS", encoding="utf-8")
    (tmp_path / "PROJECT.md").write_text("из PROJECT", encoding="utf-8")
    instructions = load_project_instructions(tmp_path)
    assert "из AGENTS" in (instructions or "")


def test_project_file_capped(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Д" * 9000, encoding="utf-8")
    instructions = load_project_instructions(tmp_path)
    assert instructions is not None and len(instructions) < 4500
    assert "обрезано" in (instructions or "")


def test_no_project_file_no_layer(tmp_path):
    assert load_project_instructions(tmp_path) is None
    prompt = build_system_prompt(tmp_path, build_registry())
    assert "## Проект" not in prompt
