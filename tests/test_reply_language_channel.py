"""Reply-language persistence shared across gateways + the /lang command."""

from __future__ import annotations

from pathlib import Path

from reeve.config import Config, Settings
from reeve.gateways.reply_language import (
    load_reply_language,
    save_reply_language,
)


def make_settings(tmp_path: Path) -> Settings:
    config = Config()
    config.storage.path = str(tmp_path / "state.json")  # isolate from the real state
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )


def test_persistence_roundtrip(tmp_path):
    settings = make_settings(tmp_path)
    assert load_reply_language(settings) is None  # default: unset
    save_reply_language(settings, "en")
    assert load_reply_language(settings) == "en"
    save_reply_language(settings, None)
    assert load_reply_language(settings) is None


def test_state_file_shaped_forHumans(tmp_path):
    settings = make_settings(tmp_path)
    save_reply_language(settings, "EN")  # case-normalized
    import json

    from reeve.gateways.reply_language import _state_path

    data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
    assert data["reply_language"] == "en"


def test_gateway_reply_language_flips_loop_and_persists(tmp_path):
    """set_reply_language applies to the built loop; the /lang command
    persists the preference and a RESTARTED gateway loads it back."""
    import reeve.gateways.telegram as tg
    from reeve.gateways.reply_language import save_reply_language

    settings = make_settings(tmp_path)
    monkey_settings = settings

    class _Loop:
        def __init__(self):
            self.lang = None

        def set_reply_language(self, lang):
            self.lang = lang

    loop = _Loop()
    gateway = tg.TelegramGateway.__new__(tg.TelegramGateway)
    gateway._settings = monkey_settings
    gateway._loop = loop
    gateway._loop_built = True
    gateway._reply_lang_value = None

    gateway.set_reply_language("en")
    assert loop.lang == "en"
    gateway.set_reply_language(None)
    assert loop.lang is None

    # The /lang command path: persist + a RESTARTED gateway loads it back.
    save_reply_language(monkey_settings, "en")
    gateway2 = tg.TelegramGateway.__new__(tg.TelegramGateway)
    gateway2._settings = monkey_settings
    gateway2._loop = _Loop()
    gateway2._loop_built = True
    gateway2._reply_lang_value = None
    assert gateway2._reply_language() == "en"
