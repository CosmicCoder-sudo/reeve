"""Vision: image loading/limits, multipart wire format, honest degrade,
storage round-trip and the server's image validation."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.context import CompressionPolicy  # noqa: E402
from reeve.core.images import (  # noqa: E402
    ImageError,
    load_image_part,
    parse_data_url,
    prepare_images,
    sniff_media_type,
)
from reeve.providers.base import ChatMessage, ImagePart, ProviderError  # noqa: E402
from reeve.storage import Storage  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")


# -------------------------------------------------------------- loading


def test_sniff_and_load_png(tmp_path):
    path = tmp_path / "картинка.png"
    path.write_bytes(PNG_BYTES)
    part = load_image_part(path)
    assert part.media_type == "image/png"
    assert part.data_url().startswith("data:image/png;base64,")


def test_webp_sniffing():
    raw = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"rest"
    assert sniff_media_type(raw) == "image/webp"


def test_rejects_garbage_and_oversize(tmp_path):
    garbage = tmp_path / "файл.png"
    garbage.write_bytes("не картинка вовсе".encode("utf-8"))
    with pytest.raises(ImageError):
        load_image_part(garbage)
    big = tmp_path / "большая.png"
    big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * (6 * 1024 * 1024))
    with pytest.raises(ImageError) as excinfo:
        load_image_part(big)
    assert "лимит" in str(excinfo.value)


def test_parse_data_url_valid_and_bad():
    part = parse_data_url(f"data:image/png;base64,{PNG_B64}")
    assert part.media_type == "image/png"
    with pytest.raises(ImageError):
        parse_data_url("data:text/plain;base64,aGVsbG8=")
    with pytest.raises(ImageError):
        parse_data_url(f"data:image/png;base64,{PNG_B64[:-3]}!!!")  # broken base64


def test_prepare_images_cap():
    png = f"data:image/png;base64,{PNG_B64}"
    with pytest.raises(ImageError) as excinfo:
        prepare_images([png] * 5)
    assert "лимите" in str(excinfo.value)


# ------------------------------------------------------------ wire format


def test_multipart_wire_format():
    message = ChatMessage(
        role="user",
        content="что на картинке?",
        images=[ImagePart(media_type="image/png", data=PNG_B64)],
    )
    wire = message.to_wire()
    assert isinstance(wire["content"], list)
    assert wire["content"][0] == {"type": "text", "text": "что на картинке?"}
    assert wire["content"][1]["type"] == "image_url"
    assert wire["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_plain_message_wire_unchanged():
    wire = ChatMessage(role="user", content="привет").to_wire()
    assert wire["content"] == "привет"


# ---------------------------------------------------------------- degrade


def _make_loop(tmp_path, provider):
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry

    registry = build_registry()
    storage = Storage(tmp_path / "v.sqlite3")
    return AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=storage,
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        context_policy=CompressionPolicy(enabled=False),
    )


def test_text_only_model_degrades_and_answers(tmp_path):
    """A 400 about images → one retry without them, with a note for the model."""
    provider = FakeProvider([
        ProviderError("Invalid content part: image input is not supported by this model", status_code=400),
        assistant_text("опишу по тексту: скриншот терминала"),
    ])
    loop = _make_loop(tmp_path, provider)
    images = [ImagePart(media_type="image/png", data=PNG_B64)]
    result = loop.run("что тут?", images=images)
    assert result.completed is True
    # The retry call carried no images; the note is visible to the model.
    second_call = provider.calls[-1]
    user_message = next(m for m in second_call if m.role == "user")
    assert user_message.images is None
    assert "Изображения убраны" in (user_message.content or "")


def test_degrade_happens_only_once(tmp_path):
    provider = FakeProvider([
        ProviderError("image input is not supported", status_code=400),
        ProviderError("image input is not supported", status_code=400),
    ])
    loop = _make_loop(tmp_path, provider)
    result = loop.run("что тут?", images=[ImagePart(media_type="image/png", data=PNG_B64)])
    assert result.completed is False
    assert result.exit_reason == "provider_error"
    assert len(provider.calls) == 2  # strip once, then fail honestly


def test_unrelated_error_keeps_images(tmp_path):
    """A failure that is not about images does not trigger the degrade."""
    provider = FakeProvider([
        ProviderError("провайдер лежит", retryable=True, kind="network"),
        assistant_text("готово"),
    ])
    loop = _make_loop(tmp_path, provider)
    result = loop.run("вопрос", images=[ImagePart(media_type="image/png", data=PNG_B64)])
    assert result.exit_reason == "provider_error"  # the loop leaves it to the chain
    assert loop._images_stripped is False
    # The transcript keeps the images — nothing was stripped.
    user_message = next(m for m in provider.calls[0] if m.role == "user")
    assert user_message.images is not None


# ---------------------------------------------------------------- storage


def test_images_round_trip_through_storage(tmp_path):
    storage = Storage(tmp_path / "img.sqlite3")
    sid = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    message = ChatMessage(
        role="user",
        content="смотри",
        images=[ImagePart(media_type="image/png", data=PNG_B64)],
    )
    storage.add_message(sid, message)
    loaded = storage.get_messages(sid)[0]
    assert loaded.images is not None and loaded.images[0].media_type == "image/png"
    assert loaded.images[0].data == PNG_B64
    # Plain messages stay image-free.
    storage.add_message(sid, ChatMessage(role="user", content="текст"))
    assert storage.get_messages(sid)[1].images is None


# ---------------------------------------------------------------- estimate


def test_estimate_counts_image_weight():
    policy = CompressionPolicy(threshold_tokens=500, keep_recent=4)
    plain = [ChatMessage(role="user", content="короткое сообщение")]
    with_image = [ChatMessage(role="user", content="короткое сообщение",
                              images=[ImagePart(media_type="image/png", data=PNG_B64)])]
    assert policy.estimate_tokens(with_image) > policy.estimate_tokens(plain) + 1000


# --------------------------------------------------------- server params


def _skeleton_dispatcher():
    """A dispatcher without __init__: only what rpc_chat_send reads."""
    from reeve.server import RpcDispatcher

    dispatcher = RpcDispatcher.__new__(RpcDispatcher)
    dispatcher._settings = type(
        "S", (), {"api_key": "k", "base_url": "u", "model": "m"}
    )()
    return dispatcher


def test_rpc_chat_send_rejects_bad_images(tmp_path):
    from reeve.server import InvalidParams

    dispatcher = _skeleton_dispatcher()
    with pytest.raises(InvalidParams) as excinfo:
        dispatcher.rpc_chat_send(
            text="привет", images=["не data-url"], stream=False,
            session_id=None, workdir=None,
        )
    assert "data-URL" in str(excinfo.value) and "пути файлов" in str(excinfo.value)


def test_rpc_chat_send_accepts_valid_images(tmp_path, monkeypatch):
    """Valid data URLs become ImageParts and reach the loop."""
    from reeve.providers.base import ProviderResponse
    from reeve.server import InvalidParams, RpcDispatcher

    captured: dict = {}

    class _Sessions:
        def send(self, text, session_id, workdir=None, images=None):
            captured["images"] = images
            captured["text"] = text

            class R:
                session_id = "s"
                final_text = "ок"
                completed = True
                exit_reason = "final_text"
                error = None

                class usage:
                    input_tokens = 0
                    output_tokens = 0
                    total_tokens = 0

            return {"reply": "ок", "session_id": "s", "completed": True,
                    "exit_reason": "final_text", "error": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                    "events": []}

    dispatcher = _skeleton_dispatcher()
    dispatcher._sessions = _Sessions()
    dispatcher._turns = type("T", (), {"start": lambda *a, **k: "x"})()
    png_url = f"data:image/png;base64,{PNG_B64}"
    dispatcher.rpc_chat_send(text="смотри", images=[png_url], session_id="s")
    assert captured["images"][0].media_type == "image/png"
