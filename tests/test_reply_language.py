"""Reply language: a UI language hint steers the agent's replies."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path) -> Settings:
    return Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def test_reply_language_directive_reaches_provider(tmp_path, monkeypatch):
    """With reply language en, the provider request carries a system row
    demanding English replies."""
    settings = make_settings(tmp_path)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    loop._provider = FakeProvider([assistant_text("Done")])
    loop.set_reply_language("en")
    result = loop.run("посчитай файлы")
    assert result.completed is True
    first_call = loop._provider.calls[0]
    system_rows = [m for m in first_call if m.role == "system"]
    assert any("English" in (m.content or "") for m in system_rows)


def test_default_ru_adds_no_directive(tmp_path):
    """Without a language pin, no extra directive row is added (the soul
    rules keep the default language)."""
    settings = make_settings(tmp_path)
    loop = build_loop(settings, Mode.ONESHOT, workdir=tmp_path, _enabled_override=[])
    loop._provider = FakeProvider([assistant_text("Готово")])
    loop.run("посчитай файлы")
    first_call = loop._provider.calls[0]
    assert len([m for m in first_call if m.role == "system"]) == 1  # only the soul row
