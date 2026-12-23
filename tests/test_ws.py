"""The minimal websocket client against a real fixture server."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from reeve.ws import WsClient, WsError

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _EchoHandler(BaseHTTPRequestHandler):
    """Upgrade to websocket and echo JSON-RPC-ish calls."""

    def do_GET(self):  # noqa: N802
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        # Stay in the handler for the life of the socket: an HTTP server
        # closes the connection the moment do_GET returns.
        while True:
            try:
                opcode, payload = self.server_read_client_frame()
                if opcode == 0x8:  # the client's close frame
                    break
                request = json.loads(payload)
                answer = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": "pong"}).encode()
                self.server_send(answer)
            except Exception as exc:  # TEMP-DEBUG
                import sys as _s
                print(f"SERVER-LOOP-FAIL: {exc!r}", file=_s.stderr, flush=True)
                return

    def server_send(self, payload: bytes) -> None:
        frame = bytearray([0x81])
        length = len(payload)
        if length < 126:
            frame.append(length)
        elif length < 65536:
            frame.append(126)
            frame += length.to_bytes(2, "big")
        else:
            frame.append(127)
            frame += length.to_bytes(8, "big")
        self.wfile.write(bytes(frame) + payload)
        self.wfile.flush()

    def server_read_client_frame(self) -> tuple[int, bytes]:
        header = self.rfile.read(2)
        masked = bool(header[1] & 0x80)
        length = header[1] & 0x7F
        if length == 126:
            length = int.from_bytes(self.rfile.read(2), "big")
        elif length == 127:
            length = int.from_bytes(self.rfile.read(8), "big")
        mask = self.rfile.read(4) if masked else b"\x00" * 4
        payload = self.rfile.read(length)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return header[0] & 0x0F, payload

    def log_message(self, *args):  # silence
        pass


@pytest.fixture()
def ws_server():
    server = HTTPServer(("127.0.0.1", 0), _EchoHandler)
    server.kept_handler = None

    def loop():
        server.serve_forever(poll_interval=0.05)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    import sys as _s
    print(f"SERVER-PORT {server.server_address[1]}", file=_s.stderr, flush=True)
    yield server
    server.shutdown()


def test_handshake_and_echo(ws_server):
    port = ws_server.server_address[1]
    import sys as _s
    print(f"CLIENT-PORT {port}", file=_s.stderr, flush=True)
    client = WsClient("127.0.0.1", port, "/", timeout=10)
    print("CLIENT-CONNECTED", file=_s.stderr, flush=True)
    # The client sends; the server (inside do_GET) unmasks, parses, answers.
    answer = json.loads(client.call_text(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})))
    assert answer["result"] == "pong" and answer["id"] == 1
    client.close()


def test_bad_handshake_refused(tmp_path: Path):
    """Its own server: the refusing handler must not poison the shared one."""
    from http.server import HTTPServer as _H

    class _Refuse(_EchoHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(400)
            self.end_headers()

    server = _H(("127.0.0.1", 0), _Refuse)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    with pytest.raises(WsError, match="рукопожатие отклонено"):
        WsClient("127.0.0.1", port, "/", timeout=5).close()
    server.shutdown()
