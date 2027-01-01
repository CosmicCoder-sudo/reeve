"""Voice notes → STT: the owner dictates, the agent reads (offline).

The Bot API is mocked like in test_telegram (extended with getFile +
file download); the transcription tool is printf/echo — no network,
no external whisper.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_telegram import make_gateway, make_settings  # noqa: E402

import reeve.gateways.telegram as tg  # noqa: E402
from reeve.gateways import stt  # noqa: E402
from reeve.gateways.stt import build_stt_argv, transcribe_with_command  # noqa: E402


# ------------------------------------------------------------- stt module

def test_argv_template_replaces_the_placeholder(tmp_path):
    argv = build_stt_argv("whisper-cli -m model.bin --output-txt {}", tmp_path / "note.ogg")
    assert argv[0] == "whisper-cli"
    assert argv[-1] == str(tmp_path / "note.ogg")
    assert "-m" in argv


def test_argv_template_without_placeholder_appends_the_file(tmp_path):
    argv = build_stt_argv("printf 'Готово'", tmp_path / "note.ogg")
    assert argv[:2] == ["printf", "Готово"]
    assert argv[-1] == str(tmp_path / "note.ogg")


def test_empty_template_is_named(tmp_path):
    with pytest.raises(ValueError, match="stt_command"):
        build_stt_argv("  ", tmp_path / "note.ogg")


def test_command_stdout_is_the_transcript(tmp_path):
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"RIFFfake")
    text = transcribe_with_command("printf 'Договор подписан'", audio, timeout=30)
    assert text == "Договор подписан"


def test_command_failure_is_reported(tmp_path):
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="код выхода"):
        transcribe_with_command("false", audio, timeout=30)


def test_empty_stdout_is_reported(tmp_path):
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="пустую строку"):
        transcribe_with_command("true", audio, timeout=30)


def test_missing_tool_is_named(tmp_path):
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="инструмент не найден"):
        transcribe_with_command("reeve-no-such-tool-xyz", audio, timeout=30)


def test_provider_transcription_multipart(tmp_path):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = request.content
        return httpx.Response(200, json={"text": "Расшифровано провайдером"})

    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"RIFFfakeogg")
    client = httpx.Client(base_url="https://x/v1", transport=httpx.MockTransport(handler))
    text = stt.transcribe_with_provider("https://x/v1", "key", "whisper-1", audio, client=client)
    assert text == "Расшифровано провайдером"
    assert captured["auth"] == "Bearer key"
    assert b"RIFFfakeogg" in captured["body"] and b"whisper-1" in captured["body"]


def test_provider_error_is_named(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="no such endpoint")

    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"x")
    client = httpx.Client(base_url="https://x/v1", transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError, match="HTTP 404"):
        stt.transcribe_with_provider("https://x/v1", "key", "whisper-1", audio, client=client)


# ------------------------------------------------------------ gateway flow

class VoiceFake:
    """Bot API mock: getFile + file download + messages."""

    def __init__(self, fail_download: bool = False) -> None:
        self.requests: list[tuple[str, object]] = []
        self.fail_download = fail_download
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        with self._lock:
            if path.startswith("/file/"):
                self.requests.append(("download", len(request.content)))
                if self.fail_download:
                    return httpx.Response(500, text="boom")
                return httpx.Response(200, content=b"RIFFfakeogg")
            payload = json.loads(request.content.decode("utf-8") or "{}")
            method = path.rsplit("/", 1)[-1]
            self.requests.append((method, payload))
            if method == "getFile":
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/abc.ogg"}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 700}})

    def texts(self) -> list[str]:
        return [payload.get("text", "") for method, payload in self.requests if method == "sendMessage"]


def voice_message(user_id=42, duration=5, update_id=1) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10 + update_id,
            "from": {"id": user_id},
            "chat": {"id": 42},
            "voice": {"duration": duration, "file_id": "file123", "mime_type": "audio/ogg"},
        },
    }


def make_voice_gateway(tmp_path, fake, *, stt_command: str = "printf 'Договор подписан'", stt_provider: bool = False):
    settings = make_settings(tmp_path)
    settings.config.telegram.stt_command = stt_command
    settings.config.telegram.stt_provider = stt_provider
    gateway, _ = make_gateway(tmp_path, fake, settings=settings)
    return gateway


def test_voice_note_becomes_prefixed_inbox_item(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake)
    gateway._handle(voice_message())
    assert gateway._inbox.qsize() == 1
    chat_id, text, parts = gateway._inbox.get_nowait()
    assert chat_id == 42
    assert text == "(голосовое сообщение) Договор подписан"
    assert parts is None


def test_template_with_placeholder_substitutes_the_file(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake, stt_command="echo Голосовое {}")
    gateway._handle(voice_message())
    _, text, _ = gateway._inbox.get_nowait()
    assert text.startswith("(голосовое сообщение) Голосовое /tmp/reeve-voice-")
    assert text.endswith(".ogg")


def test_stranger_voice_is_silently_ignored(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake)
    gateway._handle(voice_message(user_id=999))
    assert gateway._inbox.qsize() == 0
    assert fake.texts() == []


def test_unconfigured_stt_refuses_honestly(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake, stt_command="")
    gateway._handle(voice_message())
    assert gateway._inbox.qsize() == 0
    assert any("stt_command" in text for text in fake.texts())


def test_oversized_voice_refused_before_download(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake)
    gateway._handle(voice_message(duration=5000))
    assert gateway._inbox.qsize() == 0
    assert not any(method == "download" for method, _ in fake.requests)
    assert any("длиннее лимита" in text for text in fake.texts())


def test_download_failure_is_reported(tmp_path):
    fake = VoiceFake(fail_download=True)
    gateway = make_voice_gateway(tmp_path, fake)
    gateway._handle(voice_message())
    assert gateway._inbox.qsize() == 0
    assert any("скачать не удалось" in text for text in fake.texts())


def test_tool_failure_is_reported(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake, stt_command="false")
    gateway._handle(voice_message())
    assert gateway._inbox.qsize() == 0
    assert any("не расшифровано" in text for text in fake.texts())


def test_download_cap_is_honored(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "MAX_VOICE_BYTES", 5)
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake)
    gateway._handle(voice_message())
    assert gateway._inbox.qsize() == 0
    assert any("слишком большое" in text for text in fake.texts())


def test_provider_transcription_rides_the_same_path(tmp_path, monkeypatch):
    monkeypatch.setattr(
        tg, "transcribe_with_provider", lambda *args, **kwargs: "Расшифровано провайдером"
    )
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake, stt_command="", stt_provider=True)
    gateway._handle(voice_message())
    chat_id, text, parts = gateway._inbox.get_nowait()
    assert text == "(голосовое сообщение) Расшифровано провайдером"


def test_voice_answers_a_pending_clarify_question(tmp_path):
    fake = VoiceFake()
    gateway = make_voice_gateway(tmp_path, fake)
    event = threading.Event()
    box = {"answer": None, "await_text": True}
    gateway._asks["ask1"] = (event, box)
    gateway._handle(voice_message())
    assert box["answer"] == "(голосовое сообщение) Договор подписан"
    assert event.is_set()
    assert gateway._inbox.qsize() == 0
