"""OpenAI-compatible endpoint: /v1/chat/completions + /v1/models.

Any OpenAI client (IDE, web UI, script) drives the local agent; session
continuity rides a header or the fingerprint fallback."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from test_server import make_settings  # noqa: E402

from reeve.server import serve  # noqa: E402


@pytest.fixture
def oa_server(tmp_path, monkeypatch):
    """Server on an ephemeral port; the provider faked offline."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path)
    provider = FakeProvider(
        [assistant_text("готово: отчёт составлен"), assistant_text("ответ два"),
         assistant_text("ответ по заголовку")],
        repeat_last=True,
    )
    monkeypatch.setattr(reeve_runtime(), "make_provider", lambda *a, **k: provider)
    monkeypatch.setattr(reeve_runtime(), "make_main_provider", lambda *a, **k: provider)
    httpd = serve(settings, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, settings
    httpd.shutdown()


def reeve_runtime():
    import reeve.runtime

    return reeve.runtime


def test_v1_models_lists_configured_model(oa_server):
    base, _settings = oa_server
    response = httpx.get(f"{base}/v1/models")
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "list"
    assert payload["data"][0]["id"] == "fake-model"


def test_chat_completion_round_trip(oa_server):
    """An OpenAI-shaped request drives one real turn and answers in shape."""
    base, _settings = oa_server
    response = httpx.post(f"{base}/v1/chat/completions", json={
        "model": "fake-model",
        "messages": [
            {"role": "system", "content": "Ты — Рив."},
            {"role": "user", "content": "составь отчёт"},
        ],
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "chat.completion"
    assert payload["choices"][0]["message"]["role"] == "assistant"
    assert "отчёт" in payload["choices"][0]["message"]["content"]
    assert payload["usage"]["total_tokens"] > 0
    assert payload["choices"][0]["finish_reason"] == "stop"


def test_stream_refused_honestly(oa_server):
    base, _settings = oa_server
    response = httpx.post(f"{base}/v1/chat/completions", json={
        "model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True,
    })
    assert response.status_code == 400
    assert "stream" in response.json()["error"]["message"]


def test_empty_messages_refused(oa_server):
    base, _settings = oa_server
    response = httpx.post(f"{base}/v1/chat/completions", json={"messages": []})
    assert response.status_code == 400
