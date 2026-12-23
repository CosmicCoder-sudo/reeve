"""MCP over HTTP: remote servers via POST-per-request JSON-RPC."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from reeve.mcp.cache import config_fingerprint
from reeve.mcp.client import McpError
from reeve.mcp.http_client import McpHttpClient, interpolate_env, missing_credentials
from reeve.mcp.tools import build_mcp_tools

TOOLS = [
    {"name": "echo", "description": "Эхо",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]


class _Handler(BaseHTTPRequestHandler):
    """The dialect: initialize (captures a session id), tools/list, tools/call."""

    server_version = "reeve-fixture"

    def do_POST(self):  # noqa: N802 — the stdlib name
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        method = payload.get("method")
        if self.headers.get("Authorization") != "Bearer test-token-1234567890":
            self._reply(payload.get("id"), error={"code": -32000, "message": "unauthorized"}, status=401)
            return
        if method == "initialize":
            self.server.session_id = "sess-" + str(payload.get("id"))
            self._reply(payload.get("id"), result={"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}, session=True)
        elif method == "tools/list":
            if self.headers.get("Mcp-Session-Id") != self.server.session_id:
                self._reply(payload.get("id"), error={"code": -32601, "message": "unknown session"})
                return
            self._reply(payload.get("id"), result={"tools": TOOLS})
        elif method == "tools/call":
            text = payload["params"]["arguments"].get("text", "")
            self._reply(payload.get("id"), result={"content": [{"type": "text", "text": f"эхо: {text}"}]})
        else:
            self._reply(payload.get("id"), result={})

    def _reply(self, request_id, *, result=None, error=None, status=200, session=False):
        body = json.dumps({"jsonrpc": "2.0", "id": request_id, **({"result": result} if result is not None else {}), **({"error": error} if error else {})}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session and self.server.session_id:
            self.send_header("Mcp-Session-Id", self.server.session_id)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence the fixture
        pass


@pytest.fixture()
def http_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    server.session_id = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/mcp"
    server.shutdown()


def test_handshake_session_and_call(http_server):
    client = McpHttpClient("fixture", http_server, {"Authorization": "Bearer test-token-1234567890"})
    tools = client.list_tools()
    assert [t["name"] for t in tools] == ["echo"]  # session id replayed after initialize
    assert client.call_tool("echo", {"text": "привет"}) == "эхо: привет"
    client.close()


def test_bad_token_refused_honestly(http_server):
    client = McpHttpClient("fixture", http_server, {"Authorization": "Bearer wrong"})
    with pytest.raises(McpError, match="доступ отвергнут"):
        client.list_tools()


def test_env_interpolation_and_fail_closed():
    import os

    os.environ["TEST_MCP_TOKEN_X"] = "test-token-1234567890"
    try:
        assert interpolate_env("Bearer ${TEST_MCP_TOKEN_X}") == "Bearer test-token-1234567890"
        assert missing_credentials({"Authorization": "Bearer ${NOPE_MISSING_VAR}"}) != []
        client = McpHttpClient("fixture", http_server := "http://127.0.0.1:1/mcp", {"Authorization": "Bearer ${NOPE_MISSING_VAR}"})
        with pytest.raises(McpError, match="не хватает учётных данных"):
            client.list_tools()  # fails closed before any HTTP
    finally:
        os.environ.pop("TEST_MCP_TOKEN_X", None)


def test_http_tools_via_build(http_server, tmp_path):
    tools = build_mcp_tools(
        "remote", url=http_server, headers={"Authorization": "Bearer test-token-1234567890"},
        confirm=False, cwd=tmp_path, cache_path=tmp_path / "cache.json", lazy=False,
    )
    assert [t.name for t in tools] == ["mcp_remote_echo"]
    assert tools[0].run({"text": "через http"}, tmp_path) == "эхо: через http"
    # The snapshot was written with the URL in the fingerprint.
    snapshot = json.loads((tmp_path / "cache.json").read_text(encoding="utf-8"))
    fp = snapshot["servers"]["remote"]["fingerprint"]
    assert fp == config_fingerprint("", [], tmp_path, url=http_server)
    other = config_fingerprint("", [], tmp_path, url=http_server + "x")
    assert fp != other  # a moved server invalidates its snapshot
