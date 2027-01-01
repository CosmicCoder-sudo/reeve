"""Incoming webhooks: external services knock (offline, localhost only).

The listener runs on a real 127.0.0.1 socket inside the test process;
the caller never touches external network.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_telegram import make_settings  # noqa: E402

from reeve.config import Config, WebhookInEntry  # noqa: E402
from reeve.gateways.delivery import DeliveryLedger  # noqa: E402
from reeve.gateways.webhook_in import (  # noqa: E402
    boot_problems,
    build_turn_text,
    make_handler,
    serve_webhooks,
    verify_signature,
)

SECRET = "hook-secret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def make_entry(**kwargs) -> WebhookInEntry:
    defaults = {"path": "/hooks/test", "secret_env": "WEBHOOK_TEST_SECRET"}
    defaults.update(kwargs)
    return WebhookInEntry(**defaults)


def make_server(tmp_path, entries, ledger, owner_chat_id=42, turn_runner=None):
    handler = make_handler(
        entries, ledger, owner_chat_id,
        turn_runner or (lambda entry, payload: "sess-1"),
        log=lambda line: None,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.05)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return server, base


# --------------------------------------------------------------- signature

def test_signature_valid_and_constant_time_compare():
    body = b'{"action": "opened"}'
    assert verify_signature(SECRET, body, sign(body))
    assert not verify_signature(SECRET, body, sign(body, "other-secret"))
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature("", body, sign(body))  # no secret → fail closed


def test_turn_text_template_replaces_payload_verbatim():
    assert build_turn_text("Разбери: {payload}", '{"a": {"b": 1}}') == "Разбери: {\"a\": {\"b\": 1}}"
    assert "Тело события" in build_turn_text("Событие", "{}")
    assert build_turn_text("", "{}") == "{}"


def test_boot_problems_list_what_stops_the_service(tmp_path):
    config = type("C", (), {"entries": [
        make_entry(path="hooks/bad"),  # no leading slash
        make_entry(path="/dup"),
        make_entry(path="/dup"),
        make_entry(secret_env=""),
        make_entry(action="shout"),
        make_entry(path="/notify", action="notify"),
    ]})()
    problems = boot_problems(config, owner_chat_id=0)
    assert any("начинаться с «/»" in p for p in problems)
    assert any("дважды" in p for p in problems)
    assert any("secret_env пуст" in p for p in problems)
    assert any("action" in p for p in problems)
    assert any("owner_id не задан" in p for p in problems)


# ------------------------------------------------------------------ server

@pytest.fixture()
def env_secret(monkeypatch):
    monkeypatch.setenv("WEBHOOK_TEST_SECRET", SECRET)


def post(base, path, body: bytes, signature: str | None):
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Reeve-Signature"] = signature
    return httpx.post(f"{base}{path}", content=body, headers=headers, timeout=5)


def test_unknown_path_is_a_silent_404(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    server, base = make_server(tmp_path, [make_entry()], ledger)
    try:
        assert post(base, "/hooks/nothing", b"{}", sign(b"{}")).status_code == 404
        assert ledger.due() == []  # nothing processed, nothing leaked
    finally:
        server.shutdown()


def test_bad_signature_is_401_without_processing(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    server, base = make_server(tmp_path, [make_entry()], ledger)
    try:
        response = post(base, "/hooks/test", b"{}", "sha256=deadbeef")
        assert response.status_code == 401
        assert response.json() == {"error": "bad signature"}
        assert ledger.due() == []
    finally:
        server.shutdown()


def test_missing_secret_env_refuses(tmp_path, monkeypatch):
    monkeypatch.delenv("WEBHOOK_TEST_SECRET", raising=False)
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    server, base = make_server(tmp_path, [make_entry()], ledger)
    try:
        body = b"{}"
        assert post(base, "/hooks/test", body, sign(body)).status_code == 401
    finally:
        server.shutdown()


def test_non_json_body_is_400(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    server, base = make_server(tmp_path, [make_entry()], ledger)
    try:
        body = b"not json at all"
        assert post(base, "/hooks/test", body, sign(body)).status_code == 400
    finally:
        server.shutdown()


def test_oversized_body_is_413(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    server, base = make_server(tmp_path, [make_entry()], ledger)
    try:
        body = b"x" * 1_100_000
        assert post(base, "/hooks/test", body, sign(body)).status_code == 413
    finally:
        server.shutdown()


def test_notify_action_enqueues_to_the_owner_chat(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    server, base = make_server(tmp_path, [make_entry(task="Событие: {payload}")], ledger)
    try:
        body = json.dumps({"ref": "main", "action": "opened"}).encode()
        response = post(base, "/hooks/test", body, sign(body))
        assert response.status_code == 200 and response.json() == {"ok": True}
        due = ledger.due()
        assert len(due) == 1
        assert due[0].chat_id == 42
        assert '"ref": "main"' in due[0].text or '"ref":"main"' in due[0].text
        assert due[0].text.startswith("Событие:")
    finally:
        server.shutdown()


def test_turn_action_runs_an_unattended_turn(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")
    seen: list[str] = []

    def runner(entry, payload_json):
        seen.append((entry.action, payload_json))
        return "sess-42"

    server, base = make_server(
        tmp_path,
        [make_entry(action="turn", task="Разбери событие: {payload}")],
        ledger,
        turn_runner=runner,
    )
    try:
        body = b'{"n": 1}'
        response = post(base, "/hooks/test", body, sign(body))
        assert response.status_code == 200
        assert response.json() == {"ok": True, "session_id": "sess-42"}
        assert seen == [("turn", '{"n": 1}')]
        assert ledger.due() == []  # no result delivery without notify_result
    finally:
        server.shutdown()


def test_turn_runner_crash_is_an_honest_500(tmp_path, env_secret):
    ledger = DeliveryLedger(tmp_path / "deliveries.json")

    def runner(entry, payload_json):
        raise RuntimeError("всё сломалось")

    server, base = make_server(
        tmp_path, [make_entry(action="turn", task="x")], ledger, turn_runner=runner
    )
    try:
        body = b"{}"
        assert post(base, "/hooks/test", body, sign(body)).status_code == 500
    finally:
        server.shutdown()


def test_serve_webhooks_refuses_on_boot_problems(tmp_path):
    config = Config()
    config.webhooks_in.entries = [make_entry(secret_env="")]  # no secret — open door
    settings = make_settings(tmp_path)
    settings.config = config
    with pytest.raises(SystemExit, match="secret_env пуст"):
        serve_webhooks(settings, log=lambda line: None)
