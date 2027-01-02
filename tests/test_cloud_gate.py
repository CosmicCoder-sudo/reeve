"""The reeve-cloud authorization gate (reeve/cloud/gatekeeper.py).

The platform is faked at httpx.MockTransport — heartbeat/pair endpoints
answer from a handler table, no network. Server-level tests run the real
JSON-RPC server on an ephemeral port and assert the structured denial,
the allowlist and the pairing flow opening the gate.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import reeve.runtime as runtime  # noqa: E402
from fake_provider import FakeProvider, assistant_text  # noqa: E402
from reeve.cloud.credentials import (  # noqa: E402
    CloudCredentials,
    clear_credentials,
    load_credentials,
    save_credentials,
)
from reeve.cloud.gatekeeper import CloudAuthRequired, CloudGatekeeper  # noqa: E402
from reeve.config import Config, Settings  # noqa: E402
from reeve.server import RpcDispatcher, serve  # noqa: E402

CLOUD = "https://cloud.test"


def make_settings(tmp_path, require_cloud: bool = True) -> Settings:
    config = Config()
    config.server.require_cloud = require_cloud
    config.storage.path = str(tmp_path / "state" / "reeve.sqlite3")
    config.cloud.url = CLOUD
    return Settings(
        config=config,
        config_path=None,
        env_path=None,
        api_key="k",
        base_url="https://x/v1",
        model="fake-model",
    )


def link_device(tmp_path, *, validated_at=None, url: str = CLOUD) -> None:
    save_credentials(str(tmp_path / "state" / "reeve.sqlite3"), CloudCredentials(
        api_url=url,
        device_token="rvd_testtoken",
        device_id="dev-1",
        device_name="test",
        account_email="owner@test",
        last_validated_at=validated_at,
    ))


# ------------------------------------------------------------- handler table

def cloud_handler(responses: dict):
    """routes: path suffix → (status, json) or an exception to raise."""

    def handler(request: httpx.Request) -> httpx.Response:
        for suffix, outcome in responses.items():
            if request.url.path.endswith(suffix):
                if isinstance(outcome, Exception):
                    raise outcome
                status, payload = outcome
                return httpx.Response(status, json=payload)
        return httpx.Response(404, json={"error": "unexpected path"})

    return handler


def test_unlinked_is_locked(tmp_path):
    gate = CloudGatekeeper(make_settings(tmp_path))
    snapshot = gate.validate()
    assert snapshot.authorized is False
    assert snapshot.reason == "unlinked"
    assert "reeve cloud login" in snapshot.message


def test_heartbeat_ok_opens_and_persists(tmp_path):
    settings = make_settings(tmp_path)
    link_device(tmp_path)
    transport = httpx.MockTransport(cloud_handler({
        "/api/agent/heartbeat": (200, {"ok": True}),
    }))
    gate = CloudGatekeeper(settings, transport=transport)
    snapshot = gate.validate()
    assert snapshot.authorized is True
    assert snapshot.reason == "ok"
    assert snapshot.account_email == "owner@test"
    # The check stamp landed in cloud.json — the grace window counts from it.
    creds = load_credentials(str(settings.config.storage.path))
    assert creds.last_validated_at is not None


def test_revoked_token_locks(tmp_path):
    settings = make_settings(tmp_path)
    link_device(tmp_path, validated_at="2027-01-01T00:00:00+00:00")
    transport = httpx.MockTransport(cloud_handler({
        "/api/agent/heartbeat": (401, {"error": "revoked"}),
    }))
    gate = CloudGatekeeper(settings, transport=transport)
    snapshot = gate.validate()
    assert snapshot.authorized is False
    assert snapshot.reason == "revoked"


def test_offline_grace_window(tmp_path):
    settings = make_settings(tmp_path)
    link_device(tmp_path, validated_at="2027-01-01T00:00:00+00:00")
    transport = httpx.MockTransport(cloud_handler({
        "/api/agent/heartbeat": httpx.ConnectError("boom"),
    }))
    stamp = 1799000000.0  # 2027-01-02-ish, fixed for the window arithmetic
    fresh = CloudGatekeeper(settings, transport=transport, now=lambda: stamp)
    # Validated an hour ago: the outage is inside the 72 h window → serve.
    fresh.validate()
    import datetime as dt

    one_hour_ago = (dt.datetime.fromtimestamp(stamp, tz=dt.timezone.utc) - dt.timedelta(hours=1)).isoformat()
    settings2 = make_settings(tmp_path)
    link_device(tmp_path, validated_at=one_hour_ago)
    gate_fresh = CloudGatekeeper(settings2, transport=transport, now=lambda: stamp)
    snapshot = gate_fresh.validate()
    assert snapshot.authorized is True
    assert snapshot.reason == "grace"
    assert snapshot.grace_hours_left is not None and 70 < snapshot.grace_hours_left <= 72

    # Validated 100 hours ago: the window is over → locked, honest reason.
    hundred_hours_ago = (dt.datetime.fromtimestamp(stamp, tz=dt.timezone.utc) - dt.timedelta(hours=100)).isoformat()
    settings3 = make_settings(tmp_path)
    link_device(tmp_path, validated_at=hundred_hours_ago)
    gate_stale = CloudGatekeeper(settings3, transport=transport, now=lambda: stamp)
    snapshot = gate_stale.validate()
    assert snapshot.authorized is False
    assert snapshot.reason == "grace_expired"


def test_gate_disabled_serves_everything(tmp_path):
    gate = CloudGatekeeper(make_settings(tmp_path, require_cloud=False))
    snapshot = gate.validate()
    assert snapshot.authorized is True
    assert snapshot.reason == "not_required"


def test_pairing_flow_opens_the_gate(tmp_path):
    settings = make_settings(tmp_path)
    poll_token_holder: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pair/start"):
            poll_token_holder["token"] = "f" * 64
            return httpx.Response(200, json={"code": "ABCD-2345", "pollToken": poll_token_holder["token"], "expiresIn": 300})
        if path.endswith("/pair/poll"):
            assert request.url.params["pollToken"] == poll_token_holder["token"]
            return httpx.Response(200, json={
                "status": "approved",
                "deviceToken": "rvd_newtoken",
                "deviceId": "dev-9",
                "deviceName": "desktop",
                "accountEmail": "owner@test",
            })
        if path.endswith("/heartbeat"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "no"})

    transport = httpx.MockTransport(handler)
    dispatcher = RpcDispatcher.__new__(RpcDispatcher)
    from reeve.config import Settings as _S  # noqa: F401 — shape check only
    gate = CloudGatekeeper(settings, transport=transport)
    dispatcher._settings = settings
    dispatcher.gate = gate

    assert gate.authorized is False
    started = dispatcher.rpc_cloud_pair_start(url=CLOUD, device_name="desktop")
    assert started["code"] == "ABCD-2345"
    assert started["pairUrl"] == f"{CLOUD}/pair"

    result = dispatcher.rpc_cloud_pair_poll()
    assert result["status"] == "approved"
    assert result["authorized"] is True

    creds = load_credentials(str(settings.config.storage.path))
    assert creds.device_token == "rvd_newtoken"
    assert creds.account_email == "owner@test"

    # A gated method passes now; the allowlist never needed the gate.
    assert dispatcher.dispatch("ping", {})["authorized"] is True


def test_logout_locks_again(tmp_path):
    settings = make_settings(tmp_path)
    link_device(tmp_path, validated_at="2027-01-01T00:00:00+00:00")
    transport = httpx.MockTransport(cloud_handler({
        "/api/agent/revoke": (200, {"ok": True}),
        "/api/agent/heartbeat": (200, {"ok": True}),
    }))
    dispatcher = RpcDispatcher.__new__(RpcDispatcher)
    gate = CloudGatekeeper(settings, transport=transport)
    dispatcher._settings = settings
    dispatcher.gate = gate
    gate.validate()
    assert gate.authorized is True

    result = dispatcher.rpc_cloud_logout()
    assert result["authorized"] is False
    assert load_credentials(str(settings.config.storage.path)).linked is False


# ------------------------------------------------------------------ server

@pytest.fixture
def gated_server(tmp_path, monkeypatch):
    """The real server with require_cloud on and NO credentials: locked."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path)
    providers = iter([FakeProvider([assistant_text("финал")])])

    def make_provider(settings_arg, model=None):
        return next(providers)

    monkeypatch.setattr(runtime, "make_provider", make_provider)
    httpd = serve(settings, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/rpc"
    httpd.shutdown()


def test_gated_rpc_denial_is_structured(gated_server):
    with httpx.Client() as client:
        response = client.post(gated_server, json={"jsonrpc": "2.0", "id": 1, "method": "chat.new", "params": {"text": "hi"}})
    payload = response.json()
    error = payload["error"]
    assert error["code"] == -32001
    assert error["data"]["authRequired"] is True
    assert error["data"]["reason"] == "unlinked"
    assert "Рив Облако" in error["message"]


def test_ping_reports_the_gate(gated_server):
    with httpx.Client() as client:
        result = client.post(gated_server, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).json()["result"]
    assert result["authorized"] is False
    assert result["authRequired"] is True
    assert result["cloudUrl"] == CLOUD  # from [cloud] url, for the login screen


def test_allowlist_reaches_cloud_methods(gated_server):
    with httpx.Client() as client:
        status = client.post(gated_server, json={"jsonrpc": "2.0", "id": 1, "method": "cloud.status"}).json()["result"]
        setup = client.post(gated_server, json={"jsonrpc": "2.0", "id": 2, "method": "setup.status"}).json()
    assert status["required"] is True
    assert status["authorized"] is False
    assert setup.get("result") is not None  # provider setup stays reachable


def test_openai_surface_refuses_behind_gate(gated_server):
    with httpx.Client() as client:
        chat = client.post(gated_server.replace("/rpc", "/v1/chat/completions"), json={"messages": [{"role": "user", "content": "hi"}]})
        models = client.get(gated_server.replace("/rpc", "/v1/models"))
    for response in (chat, models):
        assert response.status_code == 401
        body = response.json()
        assert body["error"]["type"] == "cloud_auth"
        assert body["error"]["authRequired"] is True
