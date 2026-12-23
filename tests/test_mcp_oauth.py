"""MCP OAuth device flow: discovery, the poll ladder, refresh, the store."""

from __future__ import annotations

from pathlib import Path

import pytest

from reeve.mcp.client import McpError
from reeve.mcp.http_client import missing_credentials
from reeve.mcp.oauth import (
    DeviceFlowLogin,
    TokenStore,
    discover_endpoints,
    ensure_bearer_token,
)


def test_discovery_reads_well_known():
    def fake_get(url):
        assert "well-known/oauth-authorization-server" in url
        return {
            "device_authorization_endpoint": "https://auth.example/device",
            "token_endpoint": "https://auth.example/token",
        }

    endpoints = discover_endpoints("https://mcp.example.com/mcp", get_json=fake_get)
    assert endpoints == {"device": "https://auth.example/device", "token": "https://auth.example/token"}


def test_discovery_refuses_missing_device_grant():
    with pytest.raises(McpError, match="device-flow"):
        discover_endpoints("https://mcp.example.com/mcp", get_json=lambda url: {"token_endpoint": "x"})


def test_device_flow_full_run():
    """The ladder: device code → pending → pending → token; the owner
    prompt shows the verification URL and code."""
    calls: list[dict] = []
    prompts: list[str] = []

    def fake_post(url, fields, *, ok_errors=None):
        calls.append({"url": url, **fields})
        if "device" in url:
            return {
                "device_code": "DC123",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://auth.example/activate",
                "interval": 0,
            }
        n = len([c for c in calls if "token" in c["url"]])
        if n <= 2:
            return None if ok_errors and "authorization_pending" in ok_errors else {"error": "authorization_pending"}
        return {"access_token": "at-123", "refresh_token": "rt-456", "expires_in": 3600}

    flow = DeviceFlowLogin(
        client_id="reeve-cli",
        device_endpoint="https://auth.example/device",
        token_endpoint="https://auth.example/token",
        scope="mcp:read",
        post_form=fake_post,
        prompt=lambda main, note: prompts.append(main + " " + note),
        sleep=lambda _s: None,
    )
    token = flow.run()
    assert token["access_token"] == "at-123"
    assert token["refresh_token"] == "rt-456"
    assert token["expires_at"] > 0
    assert any("ABCD-EFGH" in p and "auth.example/activate" in p for p in prompts)
    device_call = calls[0]
    assert device_call["client_id"] == "reeve-cli" and device_call["scope"] == "mcp:read"


def test_refresh_carries_the_old_refresh_token_when_rotated_away():
    def fake_post(url, fields, *, ok_errors=None):
        assert fields["grant_type"] == "refresh_token"
        assert fields["refresh_token"] == "rt-old"
        return {"access_token": "at-new"}  # no refresh_token in the answer

    flow = DeviceFlowLogin(
        client_id="c", device_endpoint="d", token_endpoint="t",
        post_form=fake_post, sleep=lambda _s: None,
    )
    token = flow.refresh("rt-old")
    assert token["access_token"] == "at-new"
    assert token["refresh_token"] == "rt-old"  # carried: rotation must not lose it


def test_slow_down_and_errors():
    def slow(url, fields, *, ok_errors=None):
        if url == "d":
            return {"device_code": "DC", "user_code": "CODE", "verification_uri": "https://a/activate", "interval": 0}
        return {"error": "slow_down"}

    flow = DeviceFlowLogin(
        client_id="c", device_endpoint="d", token_endpoint="t",
        post_form=slow, sleep=lambda _s: None,
    )
    import itertools

    clock = iter(itertools.count())
    flow._sleep = lambda s: None
    with pytest.raises(McpError, match="отведённое время"):
        # speed up the deadline: shrink POLL by monkeypatching time budget
        import reeve.mcp.oauth as oauth

        original_monotonic = oauth.time.monotonic
        oauth.time.monotonic = lambda: next(clock) * 1000.0
        try:
            flow.run()
        finally:
            oauth.time.monotonic = original_monotonic

    def denied(url, fields, *, ok_errors=None):
        if url == "d":
            return {"device_code": "DC", "user_code": "CODE", "verification_uri": "https://a/activate", "interval": 0}
        # The real transport raises for a non-pending error.
        raise McpError("Сервер авторизации отказал: owner refused")

    flow2 = DeviceFlowLogin(
        client_id="c", device_endpoint="d", token_endpoint="t",
        post_form=denied, sleep=lambda _s: None,
    )
    with pytest.raises(McpError, match="owner refused"):
        flow2.run()


def test_token_store_roundtrip_and_permissions(tmp_path):
    store = TokenStore(tmp_path / "mcp-token-fix.json")
    assert store.load() is None  # missing → empty
    store.save({"access_token": "at", "refresh_token": "rt", "expires_at": 1.0})
    assert store.load()["access_token"] == "at"
    assert (tmp_path / "mcp-token-fix.json").stat().st_mode & 0o777 == 0o600
    store.clear()
    assert store.load() is None


def test_ensure_bearer_token_paths(tmp_path, monkeypatch):
    import time as time_module

    import reeve.mcp.oauth as oauth

    store = TokenStore(tmp_path / "tok.json")
    # Absent → the honest login hint.
    with pytest.raises(McpError, match="reeve mcp login"):
        ensure_bearer_token(store, client_id="c", server_url="https://mcp.example/mcp")

    # Expired + refresh token → refreshed in place and saved.
    store.save({"access_token": "old", "refresh_token": "rt", "expires_at": time_module.time() - 100})
    monkeypatch.setattr(oauth, "discover_endpoints", lambda url: {"device": "d", "token": "t"})

    refreshes = []

    def fake_post(url, fields, *, ok_errors=None):
        refreshes.append(fields["refresh_token"])
        return {"access_token": "fresh", "refresh_token": "rt2", "expires_in": 3600}

    class StubFlow:
        def __init__(self, **kwargs):
            self._post = kwargs.get("post_form") or fake_post

        def refresh(self, refresh_token):
            token = self._post("t", {"refresh_token": refresh_token})
            # Mimic the real normalization: expires_in -> expires_at.
            import time as _time

            return {
                "access_token": token["access_token"],
                "refresh_token": token.get("refresh_token") or refresh_token,
                "expires_at": _time.time() + float(token.get("expires_in", 3600)) - 60.0,
            }

    monkeypatch.setattr(oauth, "DeviceFlowLogin", lambda **kwargs: StubFlow(**kwargs))
    token = ensure_bearer_token(store, client_id="c", server_url="https://mcp.example/mcp")
    assert token == "fresh"
    assert refreshes == ["rt"]
    saved = store.load()
    assert saved["access_token"] == "fresh" and saved["refresh_token"] == "rt2"

    # Valid (not expired) → served from the store, no HTTP at all.
    assert ensure_bearer_token(store, client_id="c", server_url="https://mcp.example/mcp") == "fresh"
    assert refreshes == ["rt"]  # the second call never hit the wire


def test_missing_credentials_shape():
    assert missing_credentials({"Authorization": "Bearer ${NOPE}"}) != []
    assert missing_credentials({"Authorization": "Bearer real"}) == []
