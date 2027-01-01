"""Text-to-speech: the agent speaks back.

The voice loop closes: the owner dictates, the agent answers in the
same modality when configured to. The engine is whatever the owner
wires up — an argv command (piper, silero: «{text_file}» and
«{out_file}» placeholders) or the provider's OpenAI-compatible
/audio/speech endpoint with the existing .env key.

Discipline mirrors the STT module: no configuration = an honest
refusal, a failed synthesis is an error string never a broken turn,
oversized text refuses so the caller can fall back to plain text, and
the audio format is decided by magic bytes — never by extension.
"""

from __future__ import annotations

import shlex
import subprocess
import tempfile
from pathlib import Path

import httpx

OGG_MAGIC = b"OggS"


def build_tts_argv(command: str, text_file: Path, out_file: Path) -> list[str]:
    """The configured template into argv; both placeholders are required —
    a template that cannot carry the text or the output is a config mistake
    that must be named, not guessed."""
    template = command.strip()
    if not template:
        raise ValueError("tts command пуст — задайте шаблон команды в config.toml")
    if "{text_file}" not in template or "{out_file}" not in template:
        raise ValueError(
            "tts command должен содержать {text_file} и {out_file} — "
            "шаблон без них не может передать текст или забрать аудио"
        )
    argv = (
        template.replace("{text_file}", str(text_file))
        .replace("{out_file}", str(out_file))
    )
    try:
        return shlex.split(argv)
    except ValueError as exc:
        raise ValueError(f"tts command не разбирается: {exc}") from exc


def synthesize_with_command(command: str, text: str, out_file: Path, timeout: int) -> Path:
    """Run the owner's synthesizer: text rides a temp file, audio lands
    in out_file. A missing or empty output is an honest failure."""
    argv = build_tts_argv(command, Path(""), out_file)
    with tempfile.NamedTemporaryFile(
        prefix="reeve-tts-text-", suffix=".txt", delete=False, mode="w", encoding="utf-8"
    ) as text_handle:
        text_handle.write(text)
        text_file = Path(text_handle.name)
    try:
        argv = build_tts_argv(command, text_file, out_file)
        result = subprocess.run(  # noqa: S603 — argv built from the owner's config
            argv, capture_output=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"инструмент не найден: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"таймаут после {timeout} с") from exc
    finally:
        text_file.unlink(missing_ok=True)
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        tail = f": {detail[-300:]}" if detail else ""
        raise RuntimeError(f"код выхода {result.returncode}{tail}")
    if not out_file.is_file() or out_file.stat().st_size == 0:
        raise RuntimeError("инструмент не создал аудиофайл")
    return out_file


def synthesize_with_provider(
    base_url: str,
    api_key: str,
    *,
    model: str,
    voice: str,
    response_format: str,
    text: str,
    out_file: Path,
    client: httpx.Client | None = None,
    timeout: int = 120,
) -> Path:
    """POST the text to /audio/speech; the bytes land in out_file."""
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {"model": model, "voice": voice, "input": text, "response_format": response_format}
    own_client = client or httpx.Client(base_url=base_url, timeout=timeout)
    try:
        response = own_client.post("/audio/speech", headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"сеть недоступна: {exc}") from exc
    finally:
        if client is None:
            own_client.close()
    if response.status_code == 401:
        raise RuntimeError("провайдер не принял ключ (HTTP 401) — проверьте REEVE_API_KEY")
    if response.status_code == 429:
        raise RuntimeError("провайдер отвечает HTTP 429 «слишком часто» — повторите позже")
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
    if not response.content:
        raise RuntimeError("провайдер вернул пустое аудио")
    out_file.write_bytes(response.content)
    return out_file


def is_ogg(path: Path) -> bool:
    """Telegram plays OGG as a voice message; anything else rides sendAudio."""
    try:
        with path.open("rb") as handle:
            return handle.read(4) == OGG_MAGIC
    except OSError:
        return False


def synthesize(tts_config, base_url: str, api_key: str, text: str, out_file: Path, *, client: httpx.Client | None = None) -> Path:
    """The dispatcher both the tool and the gateway call: command first,
    then the provider. Refuses honestly when nothing is configured or the
    text is too long to speak."""
    if not (tts_config.command.strip() or tts_config.provider):
        raise RuntimeError(
            "озвучка не настроена: задайте [tts] command (шаблон с {text_file} и {out_file}) "
            "или tts provider = true в config.toml"
        )
    if len(text.strip()) > tts_config.max_chars:
        raise RuntimeError(f"текст длиннее {tts_config.max_chars} знаков не озвучивается")
    text = text.strip()
    if not text:
        raise RuntimeError("озвучивать нечего: текст пуст")
    if tts_config.command.strip():
        return synthesize_with_command(
            tts_config.command, text, out_file, tts_config.timeout_seconds
        )
    return synthesize_with_provider(
        base_url,
        api_key,
        model=tts_config.model,
        voice=tts_config.voice,
        response_format=tts_config.response_format,
        text=text,
        out_file=out_file,
        client=client,
        timeout=tts_config.timeout_seconds,
    )
