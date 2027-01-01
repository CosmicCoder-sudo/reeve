"""TTS: the agent speaks back (offline).

The command engine is faked with `cp` (a real binary, argv-only); the
provider engine runs against an injected httpx transport; the gateway
voice-reply flow uses the test_telegram Bot API mock.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402
from test_telegram import make_gateway, make_settings, owner_message, wait_for  # noqa: E402
from test_telegram_stream import FullFake  # noqa: E402


class TtsFake(FullFake):
    """FullFake that also answers getFile + file downloads and captures
    sendVoice/sendAudio with the caption parsed out of the multipart body."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method in ("sendVoice", "sendAudio"):
            body = request.content
            caption = ""
            marker = b'name="caption"\r\n\r\n'
            if marker in body:
                start = body.index(marker) + len(marker)
                caption = body[start : body.find(b"\r\n--", start)].decode("utf-8", "replace")
            self.requests.append((method, {"caption": caption, "bytes": len(body)}))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 900}})
        if request.url.path.startswith("/file/"):
            self.requests.append(("download", 0))
            return httpx.Response(200, content=b"RIFFfakeogg")
        if method == "getFile":
            self.requests.append(("getFile", {}))
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/x.ogg"}})
        return super().handler(request)

import reeve.gateways.telegram as tg  # noqa: E402
from reeve.gateways import tts as tts_module  # noqa: E402
from reeve.gateways.tts import (  # noqa: E402
    build_tts_argv,
    is_ogg,
    synthesize,
    synthesize_with_command,
    synthesize_with_provider,
)
from reeve.tools.tts import build_tts_tool  # noqa: E402

CP_SYNTH = "cp {text_file} {out_file}"  # the honest fake synthesizer (text bytes → sendAudio)
# A synthesizer that really produces OGG bytes → Telegram plays it as a voice
OGG_SYNTH = (
    'python3 -c "import sys; open(sys.argv[2], \'wb\').write(b\'OggS\' + open(sys.argv[1], \'rb\').read())"'
    " {text_file} {out_file}"
)


# ------------------------------------------------------------------ engine

def test_argv_template_needs_both_placeholders(tmp_path):
    argv = build_tts_argv("piper --file {text_file} --out {out_file}", tmp_path / "t.txt", tmp_path / "a.ogg")
    assert argv[0] == "piper"
    assert str(tmp_path / "t.txt") in argv
    assert str(tmp_path / "a.ogg") in argv
    with pytest.raises(ValueError, match="text_file"):
        build_tts_argv("piper --out {out_file}", tmp_path / "t.txt", tmp_path / "a.ogg")
    with pytest.raises(ValueError, match="пуст"):
        build_tts_argv("  ", tmp_path / "t.txt", tmp_path / "a.ogg")


def test_command_synthesis(tmp_path):
    out = tmp_path / "answer.ogg"
    result = synthesize_with_command(CP_SYNTH, "Привет, владелец", out, timeout=30)
    assert result == out and out.read_text(encoding="utf-8") == "Привет, владелец"


def test_command_failure_is_honest(tmp_path):
    out = tmp_path / "answer.ogg"
    with pytest.raises(RuntimeError, match="код выхода"):
        synthesize_with_command("false {text_file} {out_file}", "текст", out, timeout=30)
    with pytest.raises(RuntimeError, match="не создал аудиофайл"):
        synthesize_with_command("true {text_file} {out_file}", "текст", out, timeout=30)
    with pytest.raises(RuntimeError, match="инструмент не найден"):
        synthesize_with_command("reeve-no-such-tool {text_file} {out_file}", "текст", out, timeout=30)


def test_provider_synthesis(tmp_path):
    out = tmp_path / "answer.ogg"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "tts-1" and body["response_format"] == "opus"
        assert request.headers.get("Authorization") == "Bearer key"
        return httpx.Response(200, content=b"OggS" + b"\x00" * 40)

    audio = synthesize_with_provider(
        "https://x/v1", "key", model="tts-1", voice="alloy", response_format="opus",
        text="текст", out_file=out,
        client=httpx.Client(base_url="https://x/v1", transport=httpx.MockTransport(handler)),
    )
    assert audio == out and is_ogg(out)


def test_provider_errors_are_honest(tmp_path):
    def handler_for(code: int):
        return lambda request: httpx.Response(code, text="нет")

    out = tmp_path / "answer.ogg"
    for code, needle in ((401, "не принял ключ"), (429, "слишком часто"), (500, "HTTP 500")):
        with pytest.raises(RuntimeError, match=needle):
            synthesize_with_provider(
                "https://x/v1", "key", model="m", voice="v", response_format="opus",
                text="текст", out_file=out,
                client=httpx.Client(
                    base_url="https://x/v1", transport=httpx.MockTransport(handler_for(code))
                ),
            )


def test_dispatcher_refuses_honestly(tmp_path):
    config = make_settings(tmp_path).config.tts
    with pytest.raises(RuntimeError, match="озвучка не настроена"):
        synthesize(config, "https://x/v1", "key", "текст", tmp_path / "a.audio")
    config.command = CP_SYNTH
    with pytest.raises(RuntimeError, match="длиннее"):
        synthesize(config, "https://x/v1", "key", "ж" * 5000, tmp_path / "a.audio")
    with pytest.raises(RuntimeError, match="нечего"):
        synthesize(config, "https://x/v1", "key", "   ", tmp_path / "a.audio")


def test_ogg_magic(tmp_path):
    ogg = tmp_path / "a.ogg"
    ogg.write_bytes(b"OggS data")
    mp3 = tmp_path / "a.mp3"
    mp3.write_bytes(b"ID3 data")
    assert is_ogg(ogg) and not is_ogg(mp3)


# -------------------------------------------------------------------- tool

def make_tts_settings(tmp_path):
    settings = make_settings(tmp_path)
    settings.config.tts.command = CP_SYNTH
    return settings


def test_tool_makes_a_workdir_file(tmp_path):
    settings = make_tts_settings(tmp_path)
    tool = build_tts_tool(settings.config.tts, settings)
    assert tool is not None and tool.name == "text_to_speech"
    result = tool.run({"text": "Скажу голосом"}, tmp_path)
    assert result.startswith("Готово: аудиофайл")
    files = list((tmp_path / "tts").glob("voice-*.mp3")) + list((tmp_path / "tts").glob("voice-*.ogg"))
    assert len(files) == 1  # the temp .audio was renamed by format


def test_tool_absent_when_unconfigured(tmp_path):
    settings = make_settings(tmp_path)
    assert build_tts_tool(settings.config.tts, settings) is None


# -------------------------------------------------------- voice replies

VOICE_QUESTION = {"duration": 3, "file_id": "file123", "mime_type": "audio/ogg"}




def make_voice_gateway(tmp_path, fake, provider, *, voice_replies: str = "auto", tts_command: str = CP_SYNTH):
    settings = make_settings(tmp_path)
    settings.config.telegram.voice_replies = voice_replies
    settings.config.telegram.stt_command = "printf 'Продиктовано голосом'"  # the inbound leg
    settings.config.tts.command = tts_command
    gateway, _ = make_gateway(tmp_path, fake, provider=provider, settings=settings)
    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.core.prompt import build_system_prompt
    from reeve.storage import Storage
    from reeve.tools import build_registry

    registry = build_registry()
    gateway._loop = AgentLoop(
        provider=provider, registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=gateway.confirm),
        storage=Storage(tmp_path / "s.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry), workdir=tmp_path,
    )
    gateway._loop_built = True
    gateway._spawn(gateway._agent_worker)
    return gateway


def voice_message(user_id=42) -> dict:
    return {
        "update_id": 1,
        "message": {
            "message_id": 11, "from": {"id": user_id}, "chat": {"id": 42}, "voice": dict(VOICE_QUESTION),
        },
    }


def test_voice_note_answered_with_voice(tmp_path):
    fake = TtsFake()
    provider = FakeProvider([assistant_text("Короткий ответ голосом.")])
    gateway = make_voice_gateway(tmp_path, fake, provider, tts_command=OGG_SYNTH)
    gateway._handle(voice_message())
    assert wait_for(lambda: any(m == "sendVoice" for m in fake.methods()), timeout=5)
    voice_payload = next(p for m, p in fake.requests if m == "sendVoice")
    assert voice_payload.get("caption") == "Короткий ответ голосом."
    # the voice message was the delivery: no duplicate text answer
    time.sleep(0.2)
    assert [t for t in fake.sends() if "Короткий ответ" in t] == []
    assert gateway._ledger.due() == []


def test_non_ogg_audio_goes_as_audio_file(tmp_path):
    fake = TtsFake()
    provider = FakeProvider([assistant_text("Короткий ответ голосом.")])
    gateway = make_voice_gateway(tmp_path, fake, provider, tts_command=CP_SYNTH)
    gateway._handle(voice_message())
    assert wait_for(lambda: any(m == "sendAudio" for m in fake.methods()), timeout=5)
    audio_payload = next(p for m, p in fake.requests if m == "sendAudio")
    assert audio_payload.get("caption") == "Короткий ответ голосом."


def test_voice_replies_off_stays_text(tmp_path):
    fake = TtsFake()
    provider = FakeProvider([assistant_text("Короткий ответ голосом.")])
    gateway = make_voice_gateway(tmp_path, fake, provider, voice_replies="off")
    gateway._handle(voice_message())
    assert wait_for(lambda: gateway._ledger.due() == [], timeout=5)
    assert all(m not in ("sendVoice", "sendAudio") for m in fake.methods())


def test_broken_synthesizer_falls_back_to_text(tmp_path):
    fake = TtsFake()
    provider = FakeProvider([assistant_text("Короткий ответ голосом.")])
    gateway = make_voice_gateway(tmp_path, fake, provider, tts_command="false {text_file} {out_file}")
    gateway._handle(voice_message())
    assert wait_for(lambda: any("Короткий ответ" in t for t in fake.sends()), timeout=5)
    assert all(m not in ("sendVoice", "sendAudio") for m in fake.methods())


def test_long_answer_stays_text(tmp_path):
    fake = TtsFake()
    long_answer = "Длинный ответ, который не влезет в подпись к голосовому. " * 20
    provider = FakeProvider([assistant_text(long_answer)])
    gateway = make_voice_gateway(tmp_path, fake, provider)
    gateway._handle(voice_message())
    assert wait_for(lambda: any("Длинный ответ" in t for t in fake.sends()), timeout=5)
    assert all(m not in ("sendVoice", "sendAudio") for m in fake.methods())


def test_armed_flood_falls_back_to_text(tmp_path):
    fake = TtsFake()
    provider = FakeProvider([assistant_text("Короткий ответ голосом.")])
    gateway = make_voice_gateway(tmp_path, fake, provider, tts_command=OGG_SYNTH)
    gateway._flood.arm(42, 120)
    gateway._handle(voice_message())
    time.sleep(0.5)
    assert all(m not in ("sendVoice", "sendAudio") for m in fake.methods())  # flood wins
