"""Telegram UX pack tests: message collection (debounce merge), photo
pairing and the typing keep-alive."""

from __future__ import annotations

import base64
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import fake_provider as fp  # noqa: E402
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from test_telegram import FakeTelegram, attach_loop, make_gateway  # noqa: E402

PNG_RAW = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
PNG_B64 = base64.b64encode(PNG_RAW).decode("ascii")


class PhotoFake(FakeTelegram):
    """FakeTelegram plus getFile and the file-download route."""

    def __init__(self, photo_bytes: bytes = PNG_RAW, fail_download: bool = False) -> None:
        super().__init__()
        self._photo_bytes = photo_bytes
        self._fail_download = fail_download

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/x.png"}})
        if "/file/bot" in path:
            if self._fail_download:
                return httpx.Response(500, json={"ok": False, "description": "down"})
            return httpx.Response(200, content=self._photo_bytes)
        return super().handler(request)


def test_three_rapid_texts_merge_into_one_turn(tmp_path):
    """The owner's thought split across three messages becomes one turn."""
    fake = FakeTelegram()
    provider = FakeProvider([assistant_text("принял всё")])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._spawn(gateway._agent_worker)
    try:
        # The first goes to the worker immediately; two more land inside
        # its collection window.
        gateway._inbox.put((42, "первая мысль", None))
        time.sleep(0.1)
        gateway._inbox.put((42, "вторая мысль", None))
        gateway._inbox.put((42, "третья мысль", None))
        assert gateway._turn_done.wait(6), "ход не завершился"
        assert len(provider.calls) == 1, f"ожидался один ход, было {len(provider.calls)}"
        sent_user = next(m for m in provider.calls[0] if m.role == "user")
        assert "первая мысль" in sent_user.content
        assert "третья мысль" in sent_user.content
    finally:
        gateway.close()


def test_collection_window_bounds(tmp_path):
    """Quiet-period extension, hard cap from the first message."""
    import reeve.gateways.telegram as tg

    assert 0 < tg._COLLECT_QUIET < tg._COLLECT_CAP < 2.0


def test_photo_with_caption_pairs_into_one_turn(tmp_path):
    """«Что это?» + скриншот = один ход с картинкой, а не два ответа."""
    fake = PhotoFake()
    provider = FakeProvider([assistant_text("вижу картинку")])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._spawn(gateway._agent_worker)
    try:
        gateway._inbox.put((42, "что это?", None))
        # The photo is downloaded in the poller; the worker's window merges it.
        from reeve.providers.base import ImagePart

        gateway._inbox.put((42, "", [ImagePart(media_type="image/png", data=PNG_B64)]))
        assert gateway._turn_done.wait(6), "ход не завершился"
        assert len(provider.calls) == 1, f"один ход, было {len(provider.calls)}"
        sent_user = next(m for m in provider.calls[0] if m.role == "user")
        assert "что это?" in (sent_user.content or "")
        assert sent_user.images and sent_user.images[0].media_type == "image/png"
    finally:
        gateway.close()


def test_photo_download_failure_reports_honestly(tmp_path):
    fake = PhotoFake(fail_download=True)
    provider = FakeProvider([])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    message = {"photo": [{"file_id": "bad", "width": 1}], "caption": "",
               "chat": {"id": 42}, "from": {"id": 42}}
    gateway._handle_photo(message, 42)
    assert any("не удалось" in t for t in fake.texts())
    assert gateway._inbox.empty()


def test_typing_bubble_starts_and_stops(tmp_path):
    """The typing keep-alive fires during the turn and stops at the end."""
    fake = FakeTelegram()
    provider = FakeProvider([assistant_text("готово")])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._spawn(gateway._agent_worker)
    try:
        gateway._inbox.put((42, "вопрос", None))
        assert gateway._turn_done.wait(6)
        actions = [m for m, _p in fake.requests if m == "sendChatAction"]
        assert actions, "typing-статус не отправлялся"
        after = len(actions)
        time.sleep(2.5)  # a refresh period would have fired if still running
        actions2 = [m for m, _p in fake.requests if m == "sendChatAction"]
        assert len(actions2) == after, "typing продолжается после ответа"
    finally:
        gateway.close()


def test_typing_paused_during_approval_wait(tmp_path):
    """While the guard's buttons wait, the bubble does not refresh."""
    fake = FakeTelegram()
    outside = tmp_path.parent / "tg_typing.txt"
    provider = FakeProvider([
        fp.assistant_tool("write_file", {"path": str(outside), "content": "x"}, call_id="c"),
        assistant_text("готово"),
    ])
    gateway, _ = make_gateway(tmp_path, fake, provider)
    attach_loop(gateway, provider, tmp_path)
    gateway._spawn(gateway._agent_worker)
    try:
        gateway._inbox.put((42, "запиши наружу", None))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if any("СТРАЖ" in t for t in fake.texts()):
                break
            time.sleep(0.05)
        assert any("СТРАЖ" in t for t in fake.texts()), "страж не спросил"
        while not gateway._approval_wait.is_set() and time.monotonic() < deadline:
            time.sleep(0.05)
        during = len([m for m, _p in fake.requests if m == "sendChatAction"])
        time.sleep(2.5)  # a refresh period would have fired if not paused
        still = len([m for m, _p in fake.requests if m == "sendChatAction"])
        assert still == during, "typing не встал на паузу при вопросе стража"
    finally:
        gateway._stopped.set()
        gateway.close()
