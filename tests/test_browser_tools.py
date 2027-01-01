"""Browser tools: the SSRF floor, gating, and the CDP read path offline."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text, assistant_tool  # noqa: E402

import reeve.runtime as runtime  # noqa: E402
import reeve.tools.browser_tools as bt  # noqa: E402
from reeve.approval import Mode  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.tools.browser_tools import _check_url, build_browser_tools  # noqa: E402
from reeve.runtime import build_loop  # noqa: E402


def make_settings(tmp_path, *, browser: bool = True) -> Settings:
    settings = Settings(
        config=Config(),
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="m",
    )
    settings.config.browser.enabled = browser
    return settings


def test_ssrf_floor():
    assert _check_url("http://169.254.169.254/latest/meta-data/") is not None  # IMDS
    assert _check_url("http://127.0.0.1:8080/admin") is not None
    assert _check_url("http://192.168.1.1/router") is not None
    assert _check_url("file:///etc/passwd") is not None  # scheme
    assert _check_url("https://example.com/page") is None  # public: fine


def test_tools_registered_only_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    loop_off = build_loop(make_settings(tmp_path, browser=False), Mode.ONESHOT, workdir=tmp_path)
    assert "browser_read" not in loop_off._enabled
    loop_on = build_loop(make_settings(tmp_path, browser=True), Mode.ONESHOT, workdir=tmp_path)
    assert "browser_read" in loop_on._enabled and "browser_eval" in loop_on._enabled


def test_read_refuses_private_url_before_any_browser(tmp_path, monkeypatch):
    """The SSRF floor fires before the browser even launches."""
    reader, _, _, _ = build_browser_tools()
    launched = {"n": 0}

    class _NoLaunch:
        def read_page(self, url):
            launched["n"] += 1
            return {}

        def close(self):
            pass

    bt.session_box["session"] = _NoLaunch()
    out = reader.run({"url": "http://127.0.0.1/x"}, tmp_path)
    assert out.startswith("Ошибка") and "SSRF" in out
    assert launched["n"] == 0  # never reached the browser
    bt._close_session()


def test_read_returns_title_and_text(tmp_path):
    class _FakeSession:
        def read_page(self, url):
            assert url == "https://example.com/news"
            return {"title": "Новости", "text": "  большая новость  "}

        def close(self):
            pass

    bt.session_box["session"] = _FakeSession()
    reader, _, _, _ = build_browser_tools()
    out = reader.run({"url": "https://example.com/news"}, tmp_path)
    assert "Новости" in out and "большая новость" in out
    bt._close_session()


def test_full_loop_reads_js_page(tmp_path, monkeypatch):
    """The turn-level path: the model calls browser_read, the fake session
    answers, the owner approved via the dialog callback."""
    settings = make_settings(tmp_path)
    settings.config.tools.terminal = True

    class _FakeSession:
        def read_page(self, url):
            return {"title": "Новости", "text": "контент со страницы"}

        def close(self):
            pass

    import reeve.tools.browser_tools as bt2

    monkeypatch.setattr(bt2, "session_box", {"session": _FakeSession(), "executable": ""})
    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([
        assistant_tool("browser_read", {"url": "https://example.com"}),
        assistant_text("прочитал страницу"),
    ]))
    # INTERACTIVE: переход в браузере — действие, страж его подтверждает.
    loop = build_loop(settings, Mode.INTERACTIVE, workdir=tmp_path, confirm=lambda q: True)
    result = loop.run("прочитай страницу")
    assert result.completed is True
    tool_messages = [m for m in loop._transcript if m.role == "tool"]
    assert any("контент со страницы" in (m.content or "") for m in tool_messages)
