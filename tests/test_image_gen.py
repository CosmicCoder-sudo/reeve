"""image_generate: pictures on demand (offline).

The command engine is faked with a script producing real PNG magic;
the provider engine runs against an injected transport with both
b64_json and url answers.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_telegram import make_settings  # noqa: E402

from reeve.gateways.images import (  # noqa: E402
    build_images_argv,
    generate_with_command,
    generate_with_provider,
    sniff_suffix,
)
from reeve.tools.images import build_images_tool  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"pixels" * 20


def test_argv_template_needs_both_placeholders(tmp_path):
    argv = build_images_argv("draw --from {prompt_file} --to {out_file}", tmp_path / "p.txt", tmp_path / "o.png")
    assert argv[0] == "draw"
    assert str(tmp_path / "p.txt") in argv
    with pytest.raises(ValueError, match="prompt_file"):
        build_images_argv("draw --to {out_file}", tmp_path / "p.txt", tmp_path / "o.png")
    with pytest.raises(ValueError, match="пуст"):
        build_images_argv("  ", tmp_path / "p.txt", tmp_path / "o.png")


def test_command_generation(tmp_path):
    script = tmp_path / "fake-draw.py"
    script.write_text(
        "import sys\nopen(sys.argv[2], 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'x' * 10)\n",
        encoding="utf-8",
    )
    out = tmp_path / "banner.img"
    result = generate_with_command(
        f"python3 {script} {{prompt_file}} {{out_file}}", "баннер для магазина", out, timeout=30
    )
    assert result == out and out.read_bytes().startswith(b"\x89PNG")


def test_command_failures_are_honest(tmp_path):
    out = tmp_path / "banner.img"
    with pytest.raises(RuntimeError, match="код выхода"):
        generate_with_command("false {prompt_file} {out_file}", "текст", out, timeout=30)
    with pytest.raises(RuntimeError, match="не создал файл"):
        generate_with_command("true {prompt_file} {out_file}", "текст", out, timeout=30)
    with pytest.raises(RuntimeError, match="инструмент не найден"):
        generate_with_command("reeve-no-such-tool {prompt_file} {out_file}", "текст", out, timeout=30)


def test_provider_b64_json(tmp_path):
    out = tmp_path / "banner.img"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "dall-e-3" and body["n"] == 1
        assert request.headers.get("Authorization") == "Bearer key"
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode()}]})

    result = generate_with_provider(
        "https://x/v1", "key", model="dall-e-3", size="1024x1024", prompt="баннер",
        out_file=out, client=httpx.Client(base_url="https://x/v1", transport=httpx.MockTransport(handler)),
    )
    assert result == out and out.read_bytes() == PNG_BYTES


def test_provider_url_answer_is_fetched(tmp_path):
    out = tmp_path / "banner.img"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/generations"):
            return httpx.Response(200, json={"data": [{"url": "https://x/v1/file.png"}]})
        return httpx.Response(200, content=PNG_BYTES)

    result = generate_with_provider(
        "https://x/v1", "key", model="m", size="1024x1024", prompt="баннер",
        out_file=out, client=httpx.Client(base_url="https://x/v1", transport=httpx.MockTransport(handler)),
    )
    assert out.read_bytes() == PNG_BYTES


def test_provider_errors_are_honest(tmp_path):
    out = tmp_path / "banner.img"
    for code, needle in ((401, "не принял ключ"), (429, "слишком часто"), (500, "HTTP 500")):
        def handler(request, code=code):
            return httpx.Response(code, text="нет")

        with pytest.raises(RuntimeError, match=needle):
            generate_with_provider(
                "https://x/v1", "key", model="m", size="1024x1024", prompt="баннер",
                out_file=out, client=httpx.Client(base_url="https://x/v1", transport=httpx.MockTransport(handler)),
            )


def test_provider_without_model_is_named(tmp_path):
    out = tmp_path / "banner.img"
    with pytest.raises(RuntimeError, match="images\\] model"):
        generate_with_provider(
            "https://x/v1", "key", model="", size="1024x1024", prompt="баннер",
            out_file=out, client=httpx.Client(
                base_url="https://x/v1",
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"b64_json": ""}]})),
            ),
        )


def test_dispatcher_refuses_honestly(tmp_path):
    from reeve.gateways.images import generate

    config = make_settings(tmp_path).config.images
    with pytest.raises(RuntimeError, match="генерация не настроена"):
        generate(config, "https://x/v1", "key", "баннер", tmp_path / "a.img")
    config.command = "cp {prompt_file} {out_file}"
    with pytest.raises(RuntimeError, match="длиннее"):
        generate(config, "https://x/v1", "key", "б" * 5000, tmp_path / "a.img")
    with pytest.raises(RuntimeError, match="нечего"):
        generate(config, "https://x/v1", "key", "   ", tmp_path / "a.img")


def test_sniff_suffix_by_magic(tmp_path):
    png = tmp_path / "a.img"
    png.write_bytes(PNG_BYTES)
    jpg = tmp_path / "b.img"
    jpg.write_bytes(b"\xff\xd8\xff" + b"data")
    other = tmp_path / "c.img"
    other.write_bytes(b"unknown")
    assert sniff_suffix(png) == ".png"
    assert sniff_suffix(jpg) == ".jpg"
    assert sniff_suffix(other) == ".img"


def test_tool_makes_a_workdir_file_with_sniffed_suffix(tmp_path):
    script = tmp_path / "fake-draw.py"
    script.write_text(
        "import sys\nopen(sys.argv[2], 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'x' * 10)\n",
        encoding="utf-8",
    )
    settings = make_settings(tmp_path)
    settings.config.images.command = f"python3 {script} {{prompt_file}} {{out_file}}"
    tool = build_images_tool(settings.config.images, settings)
    assert tool is not None and tool.name == "image_generate"
    result = tool.run({"prompt": "баннер для магазина"}, tmp_path)
    assert result.startswith("Готово: изображение")
    assert list((tmp_path / "images").glob("image-*.png"))


def test_tool_absent_when_unconfigured(tmp_path):
    settings = make_settings(tmp_path)
    assert build_images_tool(settings.config.images, settings) is None
