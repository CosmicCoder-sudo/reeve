"""Browser depth: screenshots and tabs (offline).

The CDP session is a fake with the same surface — no Chrome is
launched; the SSRF floor and the guard behavior ride the real code.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import reeve.tools.browser_tools as bt  # noqa: E402
from reeve.tools.browser_tools import build_browser_tools  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"frame" * 40


class FakeSession:
    """The BrowserSession surface the new tools touch."""

    def __init__(self) -> None:
        self.tabs = [
            {"target_id": "tab-current0000000000000000", "title": "Текущая", "url": "https://example.com/a", "current": "yes"},
            {"target_id": "tab-second000000000000000000", "title": "Вторая", "url": "https://example.com/b", "current": "no"},
        ]
        self.shots: list[str] = []
        self.current_id = "tab-current0000000000000000"

    def _mark(self) -> None:
        for tab in self.tabs:
            tab["current"] = "yes" if tab["target_id"] == self.current_id else "no"

    def close(self) -> None:
        pass  # the atexit reaper touches this

    def screenshot(self, url: str = "") -> bytes:
        self.shots.append(url)
        return PNG

    def list_tabs(self) -> list[dict[str, str]]:
        self._mark()
        return [dict(tab) for tab in self.tabs]

    def new_tab(self, url: str = "about:blank") -> dict[str, str]:
        info = {"target_id": "tab-new0000000000000000000", "url": url}
        self.tabs.append({**info, "title": "", "current": "yes"})
        self.current_id = info["target_id"]
        return info

    def switch_tab(self, target_id: str) -> dict[str, str]:
        info = next((item for item in self.tabs if item["target_id"] == target_id), None)
        if info is None:
            raise RuntimeError(f"вкладка {target_id[:12]}… не найдена — посмотрите список.")
        self.current_id = target_id
        return info

    def close_tab(self, target_id: str) -> dict[str, str]:
        if len(self.tabs) <= 1:
            raise RuntimeError("это последняя вкладка")
        info = next(item for item in self.tabs if item["target_id"] == target_id)
        self.tabs = [item for item in self.tabs if item["target_id"] != target_id]
        if self.current_id == target_id:
            self.current_id = None
        return info


@pytest.fixture()
def fake():
    session = FakeSession()
    bt.session_box = {"session": session, "executable": ""}
    yield session
    bt._close_session()


def build() -> dict[str, object]:
    reader, evaluator, screenshot, tabs = build_browser_tools()
    return {"reader": reader, "evaluator": evaluator, "screenshot": screenshot, "tabs": tabs}


# ---------------------------------------------------------------- screenshot

def test_screenshot_lands_in_workdir(tmp_path, fake):
    tools = build()
    result = tools["screenshot"].run({"url": "https://example.com/report"}, tmp_path)
    assert result.startswith("Скриншот:")
    assert "vision_analyze" in result  # the composition hint
    files = list((tmp_path / "screenshots").glob("shot-*.png"))
    assert len(files) == 1 and files[0].read_bytes() == PNG
    assert fake.shots == ["https://example.com/report"]


def test_screenshot_without_url_uses_current_tab(tmp_path, fake):
    tools = build()
    result = tools["screenshot"].run({}, tmp_path)
    assert result.startswith("Скриншот:")
    assert fake.shots == [""]


def test_screenshot_refuses_private_urls(tmp_path, fake):
    tools = build()
    result = tools["screenshot"].run({"url": "http://169.254.169.254/latest/meta-data/"}, tmp_path)
    assert result.startswith("Ошибка") and "SSRF" in result or "частная" in result
    assert fake.shots == []


def test_screenshot_approval_needed_but_list_free(tmp_path, fake):
    tools = build()
    assert tools["screenshot"].approval({"url": "https://example.com"}, tmp_path) is not None
    assert tools["tabs"].approval({"action": "list"}, tmp_path) is None
    assert tools["tabs"].approval({"action": "close", "target_id": "x"}, tmp_path) is not None


# --------------------------------------------------------------------- tabs

def test_tabs_list_is_free_and_readable(tmp_path, fake):
    tools = build()
    result = tools["tabs"].run({"action": "list"}, tmp_path)
    assert result.startswith("Вкладки:")
    assert "→" in result and "←" not in result  # the current tab is marked
    assert "Текущая" in result and "Вторая" in result


def test_tabs_new_switch_close_flow(tmp_path, fake):
    tools = build()
    opened = tools["tabs"].run({"action": "new", "url": "https://example.com/new"}, tmp_path)
    assert "Открыта вкладка" in opened and "текущая" in opened
    assert fake.current_id == "tab-new0000000000000000000"
    switched = tools["tabs"].run({"action": "switch", "target_id": "tab-current0000000000000000"}, tmp_path)
    assert "Текущая вкладка" in switched
    assert fake.current_id == "tab-current0000000000000000"
    closed = tools["tabs"].run({"action": "close", "target_id": "tab-second000000000000000000"}, tmp_path)
    assert "закрыта" in closed
    assert all(item["target_id"] != "tab-second000000000000000000" for item in fake.tabs)


def test_closing_the_last_tab_refuses(tmp_path, fake):
    fake.tabs = fake.tabs[:1]
    tools = build()
    result = tools["tabs"].run({"action": "close", "target_id": fake.current_id}, tmp_path)
    assert "последняя вкладка" in result and len(fake.tabs) == 1


def test_unknown_action_and_missing_target_are_honest(tmp_path, fake):
    tools = build()
    assert "action — list" in tools["tabs"].run({"action": "shout"}, tmp_path)
    assert "target_id" in tools["tabs"].run({"action": "switch"}, tmp_path)
    result = tools["tabs"].run({"action": "switch", "target_id": "tab-missing0000000000000"}, tmp_path)
    assert "не найдена" in result


def test_ssrf_floor_holds_for_new_tabs(tmp_path, fake):
    tools = build()
    result = tools["tabs"].run({"action": "new", "url": "http://127.0.0.1:8080/admin"}, tmp_path)
    assert result.startswith("Ошибка")
    assert all("127.0.0.1" not in item["url"] for item in fake.tabs)


def test_four_tools_registered(tmp_path, monkeypatch):
    import reeve.runtime as runtime
    from reeve.approval import Mode
    from fake_provider import FakeProvider

    monkeypatch.setattr(runtime, "make_provider", lambda s, model=None: FakeProvider([]))
    settings = __import__("tests.test_browser_tools", fromlist=["make_settings"]).make_settings(tmp_path)
    loop = runtime.build_loop(settings, Mode.ONESHOT, workdir=tmp_path)
    assert {"browser_read", "browser_eval", "browser_screenshot", "browser_tabs"} <= set(loop._enabled)
