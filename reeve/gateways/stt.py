"""Voice-note transcription: the owner dictates, the agent reads.

The core takes no new dependencies — the transcription engine is
whatever the owner configures:

- ``stt_command`` — a shell-free argv template (like hooks: no shell,
  no pipes); ``{}`` is replaced by the downloaded voice file, a
  template without ``{}`` gets the path appended as the last argument.
  whisper.cpp, faster-whisper-cli or any local tool that prints the
  text to stdout.
- ``stt_provider`` — the provider's OpenAI-compatible
  ``/audio/transcriptions`` endpoint with the existing ``.env`` key.

A failed transcription is an error string, never an empty turn: the
owner is told what broke instead of the agent guessing at silence.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import httpx

# Bot API downloads are capped at 20 MB — same ceiling here.
MAX_VOICE_BYTES = 20_000_000


def build_stt_argv(command: str, audio_path: Path) -> list[str]:
    """The configured template into argv: ``{}`` is the file, else appended.

    A ValueError with a Russian explanation for an empty or unparseable
    template — config mistakes must be named, not guessed.
    """
    template = command.strip()
    if not template:
        raise ValueError("stt_command пуст — задайте шаблон команды в config.toml")
    try:
        prefix, separator, suffix = template.partition("{}")
        if separator:
            argv = shlex.split(prefix) + [str(audio_path)] + shlex.split(suffix)
        else:
            argv = shlex.split(template) + [str(audio_path)]
    except ValueError as exc:
        raise ValueError(f"stt_command не разбирается: {exc}") from exc
    if not argv:
        raise ValueError("stt_command пуст — задайте шаблон команды в config.toml")
    return argv


def transcribe_with_command(command: str, audio_path: Path, timeout: int) -> str:
    """Run the owner's transcription tool: stdout is the transcript."""
    argv = build_stt_argv(command, audio_path)
    try:
        result = subprocess.run(  # noqa: S603 — argv built from the owner's config
            argv,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"инструмент не найден: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"таймаут после {timeout} с") from exc
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        tail = f": {detail[-300:]}" if detail else ""
        raise RuntimeError(f"код выхода {result.returncode}{tail}")
    text = result.stdout.decode("utf-8", "replace").strip()
    if not text:
        raise RuntimeError("инструмент напечатал пустую строку")
    return text


def transcribe_with_provider(
    base_url: str,
    api_key: str,
    model: str,
    audio_path: Path,
    *,
    client: httpx.Client | None = None,
    timeout: int = 300,
) -> str:
    """POST the voice file to the provider's /audio/transcriptions."""
    headers = {"Authorization": f"Bearer {api_key}"}
    own_client = client or httpx.Client(base_url=base_url, timeout=timeout)
    try:
        with audio_path.open("rb") as handle:
            response = own_client.post(
                "/audio/transcriptions",
                headers=headers,
                files={"file": (audio_path.name, handle.read())},
                data={"model": model},
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"сеть недоступна: {exc}") from exc
    finally:
        if client is None:
            own_client.close()
    if response.status_code != 200:
        detail = response.text[:300]
        raise RuntimeError(f"HTTP {response.status_code}: {detail}")
    try:
        text = str(response.json().get("text") or "").strip()
    except ValueError as exc:
        raise RuntimeError("ответ не является JSON") from exc
    if not text:
        raise RuntimeError("провайдер вернул пустую расшифровку")
    return text
