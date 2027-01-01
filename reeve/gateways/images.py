"""Image generation: pictures on demand, the engine is the owner's.

The provider's OpenAI-compatible /images/generations (the key comes
from the env var [images] api_key_var names) or the owner's own argv
tool — the prompt rides a temp file ({prompt_file}), so braces and
quotes in a prompt never break the argv; the result lands in
{out_file}. Discipline mirrors TTS: nothing configured = the tool
does not exist, a failed generation is an honest error string never a
broken turn, an oversized or empty prompt refuses, and the file
format is decided by magic bytes — never by extension.
"""

from __future__ import annotations

import base64
import shlex
import subprocess
import tempfile
from pathlib import Path

import httpx

PNG_MAGIC = b"\x89PNG"
JPEG_MAGIC = b"\xff\xd8\xff"


def build_images_argv(command: str, prompt_file: Path, out_file: Path) -> list[str]:
    template = command.strip()
    if not template:
        raise ValueError("images command пуст — задайте шаблон команды в config.toml")
    if "{prompt_file}" not in template or "{out_file}" not in template:
        raise ValueError(
            "images command должен содержать {prompt_file} и {out_file} — "
            "шаблон без них не передаст запрос и не заберёт файл"
        )
    argv = template.replace("{prompt_file}", str(prompt_file)).replace("{out_file}", str(out_file))
    try:
        return shlex.split(argv)
    except ValueError as exc:
        raise ValueError(f"images command не разбирается: {exc}") from exc


def generate_with_command(command: str, prompt: str, out_file: Path, timeout: int) -> Path:
    argv = build_images_argv(command, Path(""), out_file)  # template check first
    with tempfile.NamedTemporaryFile(
        prefix="reeve-image-prompt-", suffix=".txt", mode="w", encoding="utf-8", delete=False
    ) as prompt_handle:
        prompt_handle.write(prompt)
        prompt_file = Path(prompt_handle.name)
    try:
        argv = build_images_argv(command, prompt_file, out_file)
        result = subprocess.run(  # noqa: S603 — argv built from the owner's config
            argv, capture_output=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"инструмент не найден: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"таймаут после {timeout} с") from exc
    finally:
        prompt_file.unlink(missing_ok=True)
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"код выхода {result.returncode}" + (f": {detail[-300:]}" if detail else ""))
    if not out_file.is_file() or out_file.stat().st_size == 0:
        raise RuntimeError("инструмент не создал файл изображения")
    return out_file


def generate_with_provider(
    base_url: str,
    api_key: str,
    *,
    model: str,
    size: str,
    prompt: str,
    out_file: Path,
    client: httpx.Client | None = None,
    timeout: int = 120,
) -> Path:
    """POST /images/generations; b64_json decodes, a url is fetched."""
    if not model.strip():
        raise RuntimeError("укажите [images] model в config.toml — имя модели провайдера")
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {"model": model.strip(), "prompt": prompt, "size": size, "n": 1, "response_format": "b64_json"}
    own_client = client or httpx.Client(base_url=base_url, timeout=timeout)
    try:
        response = own_client.post("/images/generations", headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"сеть недоступна: {exc}") from exc
    if response.status_code == 401:
        if client is None:
            own_client.close()
        raise RuntimeError("провайдер не принял ключ (HTTP 401) — проверьте ключ в .env")
    if response.status_code == 429:
        if client is None:
            own_client.close()
        raise RuntimeError("провайдер отвечает HTTP 429 «слишком часто» — повторите позже")
    if response.status_code != 200:
        detail = response.text[:200]
        if client is None:
            own_client.close()
        raise RuntimeError(f"HTTP {response.status_code}: {detail}")
    try:
        item = response.json()["data"][0]
    except (ValueError, KeyError, IndexError) as exc:
        if client is None:
            own_client.close()
        raise RuntimeError("ответ провайдера без data[0] — не похоже на images API") from exc
    image_bytes = b""
    b64 = item.get("b64_json")
    if b64:
        try:
            image_bytes = base64.b64decode(b64)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("b64_json не декодируется") from exc
    elif item.get("url"):
        try:
            downloaded = own_client.get(item["url"])
        except httpx.HTTPError as exc:
            raise RuntimeError(f"файл по ссылке не скачался: {exc}") from exc
        if downloaded.status_code != 200:
            raise RuntimeError(f"файл по ссылке: HTTP {downloaded.status_code}")
        image_bytes = downloaded.content
    else:
        raise RuntimeError("в ответе ни b64_json, ни url — взять картинку неоткуда")
    if not image_bytes:
        raise RuntimeError("провайдер вернул пустое изображение")
    if client is None:
        own_client.close()
    out_file.write_bytes(image_bytes)
    return out_file


def sniff_suffix(path: Path) -> str:
    """PNG/JPEG by magic bytes; the unknown keeps a neutral suffix."""
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
    except OSError:
        return ".img"
    if head.startswith(PNG_MAGIC):
        return ".png"
    if head.startswith(JPEG_MAGIC):
        return ".jpg"
    return ".img"


def generate(images_config, base_url: str, api_key: str, prompt: str, out_file: Path, *, client: httpx.Client | None = None) -> Path:
    """The dispatcher the tool calls: command first, then the provider."""
    if not (images_config.command.strip() or images_config.provider):
        raise RuntimeError(
            "генерация не настроена: задайте [images] command (шаблон с {prompt_file} и {out_file}) "
            "или images provider = true в config.toml"
        )
    prompt = prompt.strip()
    if not prompt:
        raise RuntimeError("генерировать нечего: запрос пуст")
    if len(prompt) > images_config.max_prompt_chars:
        raise RuntimeError(f"запрос длиннее {images_config.max_prompt_chars} знаков не принимается")
    if images_config.command.strip():
        return generate_with_command(images_config.command, prompt, out_file, images_config.timeout_seconds)
    return generate_with_provider(
        base_url,
        api_key,
        model=images_config.model,
        size=images_config.size,
        prompt=prompt,
        out_file=out_file,
        client=client,
        timeout=images_config.timeout_seconds,
    )
