"""A minimal RFC 6455 websocket client — stdlib only.

Enough for CDP (Chrome DevTools Protocol): the opening handshake, one
text message in flight at a time, ping/pong, a server close. No
streaming, no compression, no multiplexing — a tool that asks the
browser a question and waits for the answer needs exactly this and
nothing more. Tested against a fixture server over a real socket.
"""

from __future__ import annotations

import base64
import os
import socket
import struct
from typing import Any


class WsError(Exception):
    """The websocket connection failed or was closed by the peer."""


_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _read_exact(sock: socket.socket, count: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < count:
        chunk = sock.recv(count - len(chunks))
        if not chunk:
            raise WsError("соединение закрыто при чтении кадра")
        chunks.extend(chunk)
    return bytes(chunks)


def _read_frame(sock: socket.socket) -> tuple[int, bytes]:
    """One server frame: (opcode, payload). Client frames from the peer
    are unmasked by spec."""
    header = _read_exact(sock, 2)
    opcode = header[0] & 0x0F
    masked = bool(header[1] & 0x80)
    length = header[1] & 0x7F
    if masked:
        raise WsError("сервер прислал замаскированный кадр — так нельзя по RFC")
    if length == 126:
        length = struct.unpack(">H", _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _read_exact(sock, 8))[0]
    payload = _read_exact(sock, length) if length else b""
    if opcode == 0x8:  # close
        raise WsError("сервер закрыл соединение")
    if opcode == 0x9:  # ping → pong (payload echoed, then read on)
        _write_frame(sock, 0xA, payload)
        return _read_frame(sock)
    if opcode == 0xA:  # unsolicited pong — skip
        return _read_frame(sock)
    return opcode, payload


def _write_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytes([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header += bytes([0x80 | length])
    elif length < 65536:
        header += bytes([0x80 | 126]) + struct.pack(">H", length)
    else:
        header += bytes([0x80 | 127]) + struct.pack(">Q", length)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(header + mask + masked)


class WsClient:
    """A blocking text websocket to one endpoint."""

    def __init__(self, host: str, port: int, path: str = "/", *, timeout: float = 30.0) -> None:
        self._timeout = timeout
        self._sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(request.encode("utf-8"))
        self._handshake(key)

    def _handshake(self, key: str) -> None:
        import hashlib

        reader = _LineReader(self._sock)
        status = reader.line()
        if " 101" not in f" {status}":
            raise WsError(f"рукопожатие отклонено: {status.strip()[:120]}")
        accept_expected = base64.b64encode(
            hashlib.sha1((key + _GUID).encode()).digest()
        ).decode()
        headers: dict[str, str] = {}
        while True:
            line = reader.line()
            if not line:
                break
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        if headers.get("sec-websocket-accept") != accept_expected:
            raise WsError("рукопожатие: неверный Sec-WebSocket-Accept")

    def send_text(self, text: str) -> None:
        self._sock.settimeout(self._timeout)
        _write_frame(self._sock, 0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        self._sock.settimeout(self._timeout)
        opcode, payload = _read_frame(self._sock)
        if opcode != 0x1:
            raise WsError(f"неожиданный кадр (opcode {opcode})")
        return payload.decode("utf-8", errors="replace")

    def call_text(self, text: str) -> str:
        """Send one text message, wait for one text answer."""
        self.send_text(text)
        return self.recv_text()

    def close(self) -> None:
        try:
            _write_frame(self._sock, 0x8, b"")
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class _LineReader:
    """HTTP header lines before the frames take over."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buffer = bytearray()

    def line(self) -> str:
        while b"\r\n" not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WsError("соединение закрыто во время рукопожатия")
            self._buffer.extend(chunk)
        raw, _, self._buffer = self._buffer.partition(b"\r\n")
        return raw.decode("utf-8", errors="replace")
