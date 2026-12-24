"""Vision fallback ([vision]): describe-and-inject on image refusal,
the vision_analyze tool, config wiring."""

from __future__ import annotations

import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.core.loop import AgentLoop  # noqa: E402
from reeve.core.vision import (  # noqa: E402
    build_vision_analyze_tool,
    describe_images,
    vision_describer,
    vision_ready,
)
from reeve.providers.base import ChatMessage, ImagePart, ProviderResponse, Usage  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402

PNG_PART = ImagePart(media_type="image/png", data=base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode())


def make_settings(tmp_path, vision_model="vm-model") -> Settings:
    config = Config()
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.vision.model = vision_model
    settings = Settings(config=config, config_path=None, env_path=None,
                        api_key="k", base_url="https://x/v1", model="m")
    settings.vision_api_key = "vk" if vision_model else ""
    return settings


class StubVision:
    """The vision provider stub: same complete() interface."""

    def __init__(self, description="На картинке кот", usage=None):
        self.description = description
        self.usage = usage if usage is not None else Usage()
        self.calls: list[ChatMessage] = []

    def complete(self, messages, tools=None, **kwargs):
        self.calls.extend(messages)
        return ProviderResponse(
            message=ChatMessage(role="assistant", content=self.description),
            usage=self.usage,
        )


def test_vision_ready_and_describer(tmp_path):
    settings = make_settings(tmp_path)
    assert vision_ready(settings)
    assert callable(vision_describer(settings))
    settings.config.vision.model = ""
    assert not vision_ready(settings)
    assert vision_describer(settings) is None


def test_describe_images_wraps_and_counts(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    stub = StubVision("На картинке кот", usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15))
    import reeve.core.vision as vision

    monkeypatch.setattr(vision, "_vision_provider", lambda s: stub)
    result = describe_images(settings, [PNG_PART], "что тут?")
    assert result is not None
    descriptions, usage, calls = result
    assert descriptions == ["[Картинка 1: На картинке кот]"]
    assert usage.total_tokens == 15 and calls == 1
    # The owner's question rode into the describe prompt.
    assert "что тут?" in (stub.calls[0].content or "")

    # Unconfigured → None (the caller keeps the plain strip).
    settings.config.vision.model = ""
    assert describe_images(settings, [PNG_PART], "что тут?") is None


def test_describe_failure_degrades_to_named_miss(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    stub = StubVision()
    import reeve.core.vision as vision

    monkeypatch.setattr(vision, "_vision_provider", lambda s: stub)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(stub, "complete", boom)
    descriptions, _usage, calls = describe_images(settings, [PNG_PART], "")
    assert calls == 0
    assert "описание не удалось" in descriptions[0]


def _make_loop(tmp_path, script, describer):
    workdir = tmp_path / "work"
    workdir.mkdir()
    storage = Storage(tmp_path / "state" / "reeve.sqlite3")
    loop = AgentLoop(
        provider=FakeProvider(script),
        registry=build_registry(),
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),
        storage=storage,
        system_prompt="Ты — Рив.",
        workdir=workdir,
        vision_describer=describer,
    )
    return loop, storage


def test_loop_injects_descriptions_on_refusal(tmp_path):
    """The main model refuses multipart (a 400-shaped error); the vision
    descriptions ride into the user row and the spend folds in."""
    from reeve.providers.base import ProviderError
    boom = ProviderError("400: image content part rejected")
    script = [boom, assistant_text("на картинке кот, отвечаю по нему")]
    stub = StubVision("На картинке рыжий кот", usage=Usage(input_tokens=7, output_tokens=3, total_tokens=10))

    def describer(images, question):
        return ([f"[Картинка 1: {stub.description}]"], stub.usage, 1)

    loop, storage = _make_loop(tmp_path, script, describer)
    result = loop.run("что на картинке?", images=[PNG_PART])
    assert result.completed, result.error
    assert "кот" in result.final_text
    user_rows = [m for m in loop._transcript if m.role == "user"]
    assert any("[Картинка 1: На картинке рыжий кот]" in (m.content or "") for m in user_rows)
    # The vision spend folded into the turn: main call (15) + describe (10).
    assert result.usage.total_tokens == 25
    assert result.api_calls == 2
    storage.close()


def test_loop_plain_strip_without_vision(tmp_path):
    from reeve.providers.base import ProviderError
    boom = ProviderError("400: image content part rejected")
    script = [boom, assistant_text("без картинок не могу")]
    loop, storage = _make_loop(tmp_path, script, None)
    result = loop.run("что на картинке?", images=[PNG_PART])
    assert result.completed
    user_rows = [m for m in loop._transcript if m.role == "user"]
    assert any("Изображения убраны" in (m.content or "") for m in user_rows)
    assert not any("[Картинка" in (m.content or "") for m in user_rows)
    storage.close()


def test_tool_inside_free_outside_needs_approval(tmp_path):
    settings = make_settings(tmp_path)
    tool = build_vision_analyze_tool(settings)
    workdir = tmp_path / "work"
    workdir.mkdir()
    inside = workdir / "pic.png"
    inside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    assert tool.approval({"path": "pic.png"}, workdir) is None
    assert tool.approval({"path": str(outside)}, workdir) is not None
    assert tool.approval({"path": str(inside)}, workdir) is None


def test_tool_honest_without_vision(tmp_path):
    settings = make_settings(tmp_path, vision_model="")
    tool = build_vision_analyze_tool(settings)
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    text = tool.run({"path": "pic.png"}, workdir)
    assert "vision-модель не настроена" in text


def test_tool_describes_with_vision(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    stub = StubVision("На картинке кот")
    import reeve.core.vision as vision

    monkeypatch.setattr(vision, "_vision_provider", lambda s: stub)
    tool = build_vision_analyze_tool(settings)
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    text = tool.run({"path": "pic.png", "question": "кто тут?"}, workdir)
    assert text == "На картинке кот"
    assert "кто тут?" in (stub.calls[0].content or "")

    # Bad bytes → an honest tool error, never a crash.
    (workdir / "bad.png").write_bytes(b"not an image at all")  # magic sniffs it out
    text = tool.run({"path": "bad.png"}, workdir)
    assert text.startswith("Ошибка:")


def test_settings_vision_key_env_var(tmp_path, monkeypatch):
    """[vision] api_key_var names the env variable holding the key."""
    config_path = tmp_path / "config.toml"
    config_path.write_text('[vision]\nmodel = "vm"\napi_key_var = "VISION_KEY"\n', encoding="utf-8")
    monkeypatch.setenv("VISION_KEY", "eye-key")
    from reeve.config import load_settings

    settings = load_settings(config_path)
    assert settings.config.vision.model == "vm"
    assert settings.vision_api_key == "eye-key"
    assert vision_ready(settings)
