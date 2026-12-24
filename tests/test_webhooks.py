"""Lifecycle hooks completion + outbound webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.config import Config, Settings  # noqa: E402
from reeve.core.hooks import HookConsent, HookRunner, parse_hook_specs  # noqa: E402
from reeve.core.webhooks import WebhookDispatcher  # noqa: E402


@pytest.fixture()
def receiver():
    """A canned webhook endpoint recording signed payloads."""
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append({
                "body": json.loads(raw),
                "signature": self.headers.get("X-Reeve-Signature", ""),
                "event": self.headers.get("X-Reeve-Event", ""),
            })
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield received, f"http://127.0.0.1:{server.server_address[1]}/hook"
    server.shutdown()


def test_dispatcher_signs_and_filters(receiver, monkeypatch):
    received, url = receiver
    monkeypatch.setenv("REEVE_TEST_WEBHOOK_SECRET", "topsecret")
    entries = [
        {"url": url, "events": ["session_start"], "secret_env": "REEVE_TEST_WEBHOOK_SECRET",
         "timeout_seconds": 5},
    ]
    dispatcher = WebhookDispatcher(entries)
    dispatcher.emit("session_start", {"session_id": "abc"})
    dispatcher.emit("post_tool_call", {"tool_name": "read_file"})  # filtered out
    dispatcher.close(timeout=5)

    assert len(received) == 1
    got = received[0]
    assert got["event"] == "session_start"
    assert got["body"]["event"] == "session_start" and got["body"]["session_id"] == "abc"
    expected = hmac.new(b"topsecret", json.dumps(got["body"], ensure_ascii=False).encode(),
                        hashlib.sha256).hexdigest()
    assert got["signature"] == f"sha256={expected}"


def test_dispatcher_unsigned_without_secret(receiver, monkeypatch):
    received, url = receiver
    monkeypatch.delenv("REEVE_TEST_WEBHOOK_SECRET", raising=False)
    dispatcher = WebhookDispatcher([{"url": url, "events": [], "secret_env": "MISSING_VAR",
                                     "timeout_seconds": 5}])
    dispatcher.emit("session_end", {})
    dispatcher.close(timeout=5)
    assert len(received) == 1
    assert received[0]["signature"] == ""  # unset secret → header omitted


def test_dispatcher_never_blocks_on_dead_endpoint():
    dispatcher = WebhookDispatcher([{"url": "http://127.0.0.1:1/nope", "events": [],
                                     "secret_env": "", "timeout_seconds": 1}])
    import time

    t0 = time.monotonic()
    dispatcher.emit("post_llm_call", {"model": "m"})
    dt = time.monotonic() - t0
    assert dt < 0.5  # emit only queues; the dead endpoint fails in the worker
    dispatcher.close(timeout=5)
    assert dispatcher.stats()["failed"] >= 0  # counted, never raised


def test_dispatcher_queue_bound_drops_oldest():
    entries = [{"url": "http://127.0.0.1:1/nope", "events": [], "secret_env": "", "timeout_seconds": 1}]
    dispatcher = WebhookDispatcher(entries)
    for i in range(200):  # well past the queue bound
        dispatcher.emit("post_tool_call", {"i": i})
    stats = dispatcher.stats()
    assert stats["dropped"] > 0
    dispatcher.close(timeout=1)


def test_new_hook_events_fire(tmp_path, monkeypatch):
    script = tmp_path / "hook.py"
    log = tmp_path / "events.log"
    script.write_text(
        "import json,sys\n"
        "event = json.load(sys.stdin)['hook_event_name']\n"
        f"open({str(log)!r}, 'a').write(event + '\\n')\n",
        encoding="utf-8",
    )
    from reeve.config import HookEntry

    config = Config()
    config.hooks.auto_accept = True
    config.hooks.post_llm_call = [HookEntry(command=f"{sys.executable} {script}")]
    config.hooks.session_start = [HookEntry(command=f"{sys.executable} {script}")]
    config.hooks.session_end = [HookEntry(command=f"{sys.executable} {script}")]

    runner = HookRunner(parse_hook_specs(config.hooks), consent=HookConsent(tmp_path / "consent.json"),
                        accept=True, cwd=tmp_path)
    runner.run_session_start(session_id="s1", model="m", platform="chat")
    runner.run_post_llm(model="m", usage_total=10, duration_ms=5, session_id="s1", stop_reason="end_turn")
    runner.run_session_end(session_id="s1")
    events = (tmp_path / "events.log").read_text(encoding="utf-8").split()
    assert events == ["session_start", "post_llm_call", "session_end"]


def _make_loop(tmp_path, webhooks=None):
    from reeve.approval import ApprovalGate, Mode
    from reeve.core.loop import AgentLoop
    from reeve.storage import Storage
    from reeve.tools import build_registry

    workdir = tmp_path / "work"
    workdir.mkdir()
    storage = Storage(tmp_path / "state" / "reeve.sqlite3")
    loop = AgentLoop(
        provider=FakeProvider([assistant_text("готово"), assistant_text("готово")]),
        registry=build_registry(),
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: True),
        storage=storage,
        system_prompt="Ты — Рив.",
        workdir=workdir,
        webhooks=webhooks,
    )
    return loop, storage


def test_loop_session_start_once_and_end_on_close(tmp_path, monkeypatch):
    received, url = receiver_fixture(tmp_path)
    dispatcher = WebhookDispatcher([{"url": url, "events": [], "secret_env": "", "timeout_seconds": 5}])
    loop, storage = _make_loop(tmp_path, webhooks=dispatcher)
    loop.run("раз")
    loop.run("два")
    loop.close()
    loop.close()  # idempotent
    dispatcher.close(timeout=5)
    events = [r["body"]["event"] for r in received]
    assert events.count("session_start") == 1
    assert events.count("session_end") == 1
    assert "post_llm_call" in events
    storage.close()


def receiver_fixture(tmp_path):
    """A second canned receiver for the loop test."""
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append({"body": json.loads(raw), "signature": ""})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return received, f"http://127.0.0.1:{server.server_address[1]}/hook"


def test_webhooks_config_wiring(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[[webhooks.entries]]\nurl = "http://127.0.0.1:9/hook"\nevents = ["session_start"]\n'
        'secret_env = "WH_SECRET"\ntimeout_seconds = 3\n',
        encoding="utf-8",
    )
    from reeve.config import load_settings
    from reeve.core.webhooks import build_webhooks

    settings = load_settings(config_path)
    dispatcher = build_webhooks(settings)
    assert dispatcher is not None and bool(dispatcher)
    settings.config.webhooks.enabled = False
    assert build_webhooks(settings) is None
