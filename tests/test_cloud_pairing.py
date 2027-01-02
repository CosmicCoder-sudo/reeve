"""Tests for the cloud client and pairing flow: httpx.MockTransport (no
network), device-flow polling, CLI cloud commands."""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

import reeve.cli as cli
from reeve.cloud.client import CloudClient, CloudError
from reeve.cloud.pairing import pair_device
from reeve.cloud.credentials import CloudCredentials, clear_credentials, load_credentials, save_credentials

runner = CliRunner()


def all_output(result) -> str:
    try:
        stderr = result.stderr or ""
    except Exception:  # noqa: BLE001 — в старых версиях stderr недоступен
        stderr = ""
    return result.output + stderr


# ---------------------------------------------------------------- client

def make_client(handler, token: str = "tok") -> CloudClient:
    return CloudClient("https://cloud.test", token, transport=httpx.MockTransport(handler))


def test_sync_sends_bearer_and_payload():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        seen["payload"] = httpx.Request(request.method, request.url).read()
        return httpx.Response(200, json={"accepted": {"sessions": 1}})

    client = make_client(handler, token="rvd_abc")
    answer = client.sync({"sessions": [{"localId": "s1"}]})
    assert answer["accepted"]["sessions"] == 1
    assert seen["auth"] == "Bearer rvd_abc"


def test_pair_start_runs_without_bearer():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"code": "ABCD-1234", "pollToken": "p1", "expiresIn": 300})

    client = make_client(handler, token="rvd_abc")
    answer = client.pair_start("device")
    assert answer["code"] == "ABCD-1234"
    assert seen["auth"] is None  # pairing has no token yet


def test_http_error_raises_cloud_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    client = make_client(handler)
    with pytest.raises(CloudError):
        client.heartbeat()


def test_connect_error_raises_cloud_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = make_client(handler)
    with pytest.raises(CloudError):
        client.heartbeat()


# --------------------------------------------------------------- pairing

def scripted_client(poll_states: list[dict]) -> CloudClient:
    """pair/start answers a fixed code; pair/poll pops the next state."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/agent/pair/start":
            return httpx.Response(200, json={"code": "ABCD-1234", "pollToken": "p1", "expiresIn": 60})
        if request.url.path == "/api/agent/pair/poll":
            state = poll_states.pop(0) if poll_states else {"status": "expired"}
            return httpx.Response(200, json=state)
        return httpx.Response(404)

    return make_client(handler)


def test_pair_device_returns_approved_payload():
    prompts: list[tuple[str, str]] = []
    client = scripted_client([
        {"status": "pending"},
        {"status": "approved", "deviceToken": "rvd_1", "deviceId": "d1",
         "deviceName": "box", "accountEmail": "owner@example.com"},
    ])
    result = pair_device(
        client, "box",
        prompt=lambda main, note: prompts.append((main, note)),
        sleep=lambda seconds: None,
    )
    assert result["deviceToken"] == "rvd_1"
    assert result["accountEmail"] == "owner@example.com"
    assert "ABCD-1234" in prompts[0][0]
    assert "/pair" in prompts[0][1]


def test_pair_device_expired_raises():
    client = scripted_client([{"status": "expired"}])
    with pytest.raises(CloudError):
        pair_device(client, "box", prompt=lambda a, b: None, sleep=lambda s: None)


def test_pair_device_timeout_raises(monkeypatch):
    monkeypatch.setattr("reeve.cloud.pairing.time", _FakeTime())
    client = scripted_client([{"status": "pending"}] * 1000)
    with pytest.raises(CloudError):
        pair_device(
            client, "box",
            prompt=lambda a, b: None,
            sleep=lambda s: None,
            poll_interval=0.0,
            timeout=0.05,
        )


class _FakeTime:
    """time.monotonic that jumps faster than polling advances."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        self.now += 10.0
        return self.now


# -------------------------------------------------------------------- CLI

@pytest.fixture
def configured(tmp_path, monkeypatch):
    """config.toml in a temp folder; the state home stays isolated
    (conftest autouse), so credentials land in a private folder."""
    monkeypatch.chdir(tmp_path)
    for name in ("REEVE_CONFIG", "REEVE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config.toml"
    config.write_text("[provider]\nname = \"test\"\n", encoding="utf-8")
    return config


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def test_cloud_status_unlinked(configured):
    result = runner.invoke(cli.app, ["cloud", "status", "--config", str(configured)])
    assert result.exit_code == 0
    assert "не привязано" in all_output(result)


def test_cloud_login_saves_credentials(configured, monkeypatch):
    class FakeClient:
        def __init__(self, url, token="") -> None:
            self.base_url = url

        def pair_start(self, name):
            return {"code": "ABCD-1234", "pollToken": "p1", "expiresIn": 60}

        def pair_poll(self, token):
            return {
                "status": "approved", "deviceToken": "rvd_1", "deviceId": "d1",
                "deviceName": "box", "accountEmail": "owner@example.com",
            }

        def close(self) -> None:
            pass

    monkeypatch.setattr("reeve.cloud.client.CloudClient", FakeClient)
    result = runner.invoke(
        cli.app, ["cloud", "login", "--url", "https://cloud.test", "--config", str(configured)]
    )
    assert result.exit_code == 0, all_output(result)
    assert "связано" in all_output(result)

    # The saved credentials resolve through the same isolated state home.
    from reeve.config import load_settings

    settings = load_settings(config_path=configured)
    creds = load_credentials(settings.resolve_storage_path())
    assert creds.device_token == "rvd_1"
    assert creds.account_email == "owner@example.com"


def test_cloud_sync_without_link_fails(configured):
    result = runner.invoke(cli.app, ["cloud", "sync", "--config", str(configured)])
    assert result.exit_code != 0
    assert "привязки" in all_output(result)


def test_cloud_logout_without_link(configured):
    result = runner.invoke(cli.app, ["cloud", "logout", "--config", str(configured)])
    assert result.exit_code == 0
    assert "Привязка снята" in all_output(result)


def test_cloud_logout_revokes_then_clears(configured, monkeypatch):
    from reeve.config import load_settings

    settings = load_settings(config_path=configured)
    real_path = settings.resolve_storage_path()
    save_credentials(real_path, CloudCredentials(api_url="https://cloud.test", device_token="rvd_x"))

    revoked: list[bool] = []

    class FakeClient:
        def __init__(self, url, token="") -> None:
            pass

        def revoke(self):
            revoked.append(True)
            return {}

        def close(self) -> None:
            pass

    monkeypatch.setattr("reeve.cloud.client.CloudClient", FakeClient)
    result = runner.invoke(cli.app, ["cloud", "logout", "--config", str(configured)])
    assert result.exit_code == 0
    assert revoked == [True]
    assert load_credentials(real_path).linked is False
    clear_credentials(real_path)
