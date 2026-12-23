"""Batch-9 polish: bootstrap hardening, reasoning-tag strip, telegram
command menu sanitization, i18n catalogs."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from reeve.bootstrap import harden_path  # noqa: E402
from reeve.core.reasoning_tags import strip_reasoning_tags  # noqa: E402


# ------------------------------------------------------------ hardening


def test_harden_path_drops_empty_and_relative(monkeypatch):
    monkeypatch.setenv("PATH", f":/usr/bin:{os.curdir}:/bin")
    dropped = harden_path()
    assert dropped >= 2  # the empty entry and the cwd entry
    entries = os.environ["PATH"].split(os.pathsep)
    assert all(e.strip() and os.path.isabs(e.strip()) for e in entries)


def test_harden_path_keeps_absolute(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert harden_path() == 0
    assert os.environ["PATH"] == "/usr/bin:/bin"


# --------------------------------------------------------- reasoning tags


def test_strip_closed_think_block():
    assert strip_reasoning_tags("<think>внутренний монолог</think>Ответ готов") == "Ответ готов"


def test_strip_unterminated_tail():
    assert strip_reasoning_tags("Ответ начал<span") == "Ответ начал<span"  # нет тега — не трогаем
    assert strip_reasoning_tags("Ответ начал<think>и оборвался") == "Ответ начал"


def test_strip_orphan_tool_call_xml():
    text = "Вот ответ.\n<tool_call>{\"name\": \"x\"}</tool_call>"
    assert strip_reasoning_tags(text) == "Вот ответ."
    gemma = 'Функция вызвана.<function name="search">{"q": "1"}</function>'
    assert strip_reasoning_tags(gemma) == "Функция вызвана."


def test_strip_keeps_normal_text():
    assert strip_reasoning_tags("Обычный ответ без разметки") == "Обычный ответ без разметки"


# ------------------------------------------------------- telegram menu


def test_publish_menu_sanitizes_names(tmp_path):
    """BotFather rules: [a-z0-9_] only, ≤32; the Fake captures the call."""
    import reeve.gateways.telegram as tg

    sent = {}

    class Fake:
        def set_my_commands(self, commands):
            sent["commands"] = commands

    gateway = tg.TelegramGateway.__new__(tg.TelegramGateway)
    gateway._client = Fake()
    gateway._log = lambda *_: None
    gateway._publish_command_menu()
    names = [name for name, _desc in sent["commands"]]
    assert all(re.fullmatch(r"[a-z0-9_]{1,32}", name) for name in names)
    assert names == ["start", "status", "pending"]


# ------------------------------------------------------------------ i18n


def test_i18n_layered_fallback(tmp_path, monkeypatch):
    import importlib

    import reeve.i18n as i18n

    monkeypatch.setattr(i18n, "_BUNDLED_DIR", tmp_path / "bundled")
    monkeypatch.setattr(i18n, "_user_dir", lambda: tmp_path / "user")
    i18n._cache.clear()
    (tmp_path / "bundled").mkdir()
    (tmp_path / "bundled" / "ru.json").write_text(
        '{"key.base": "базовый текст", "key.both": "из каталога"}', encoding="utf-8"
    )
    (tmp_path / "user").mkdir()
    (tmp_path / "user" / "ru.json").write_text(
        '{"key.both": "из оверлея"}', encoding="utf-8"
    )
    assert i18n.t("key.base") == "базовый текст"      # bundled serves
    assert i18n.t("key.both") == "из оверлея"          # overlay wins
    assert i18n.t("key.missing") == "key.missing"      # bare-key fallback


def test_i18n_format_kwargs(tmp_path, monkeypatch):
    import reeve.i18n as i18n

    monkeypatch.setattr(i18n, "_BUNDLED_DIR", tmp_path / "bundled")
    monkeypatch.setattr(i18n, "_user_dir", lambda: tmp_path / "user")
    (tmp_path / "bundled").mkdir()
    (tmp_path / "bundled" / "ru.json").write_text(
        '{"row": "строк: {count}"}', encoding="utf-8"
    )
    i18n._cache.clear()
    assert i18n.t("row", count=7) == "строк: 7"
