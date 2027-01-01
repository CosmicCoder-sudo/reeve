"""Incoming webhooks: external services knock, the agent hears them.

GitHub sends a PR event, a form service POSTs a lead — a local agent
should hear them without exposing the JSON-RPC server. A tiny
ThreadingHTTPServer listens on localhost: each configured entry is a
path with an HMAC-SHA256 secret (the env variable `secret_env` names);
a verified payload becomes either a notification to the owner's chat
(the delivery ledger the Telegram daemon drains) or an unattended
agent turn (`{payload}` inside the task is replaced with the JSON
body).

Discipline: 404 for unknown paths (the listener does not admit it
exists), 401 for a bad signature (constant-time compare, no oracle),
JSON only, the body capped; the turn runs behind the unattended guard
— dangerous actions are refused, as everywhere unattended. Nothing
listens until the owner runs `reeve webhooks serve`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from reeve.config import Settings, WebhookInEntry
from reeve.gateways.delivery import DeliveryLedger

MAX_BODY_BYTES = 1_000_000
MAX_PAYLOAD_CHARS = 4_000
SIGNATURE_HEADER = "X-Reeve-Signature"


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """HMAC-SHA256 over the raw body; constant-time, fail-closed."""
    if not secret:
        return False  # no secret configured — an unsigned webhook is an open door
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256=") :].strip().lower())


def build_turn_text(task: str, payload_json: str) -> str:
    """The turn task: `{payload}` is replaced verbatim (str.format is
    off-limits — braces in a foreign payload would crash the template)."""
    if "{payload}" in task:
        return task.replace("{payload}", payload_json)
    if task.strip():
        return f"{task.strip()}\n\n--- Тело события ---\n{payload_json}"
    return payload_json


def boot_problems(config: Any, owner_chat_id: int) -> list[str]:
    """What stops `reeve webhooks serve` from starting at all."""
    problems: list[str] = []
    paths: set[str] = set()
    for entry in config.entries:
        path = entry.path.strip()
        if not path.startswith("/"):
            problems.append(f"путь «{entry.path}» должен начинаться с «/»")
        elif path in paths:
            problems.append(f"путь «{path}» указан дважды")
        paths.add(path)
        if not entry.secret_env.strip():
            problems.append(f"путь «{path}»: secret_env пуст — вебхук без секрета не запускается")
        if entry.action not in ("notify", "turn"):
            problems.append(f"путь «{path}»: action — «notify» или «turn», получено «{entry.action}»")
        if entry.action == "notify" and owner_chat_id <= 0:
            problems.append(
                f"путь «{path}»: действие notify, но telegram.owner_id не задан — "
                "некому доставлять"
            )
    return problems


def default_turn_runner(
    settings: Settings, entry: WebhookInEntry, payload_json: str
) -> str | None:
    """One unattended turn per webhook hit; returns the session id."""
    from reeve.approval import Mode
    from reeve.runtime import build_loop

    loop = build_loop(settings, Mode.SCHEDULED, platform="webhook")
    try:
        result = loop.run(build_turn_text(entry.task, payload_json))
    finally:
        loop.close()  # session_end hooks/webhooks fire on the way out
    return result.session_id


def make_handler(
    entries: list[WebhookInEntry],
    ledger: DeliveryLedger | None,
    owner_chat_id: int,
    turn_runner: Callable[[WebhookInEntry, str], str | None],
    log: Callable[[str], None],
) -> type:
    """The request handler with its dependencies as class attributes."""

    class WebhookHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 — stdlib naming
            self._reply(405, {"error": "only POST"})

        def do_POST(self) -> None:  # noqa: N802 — stdlib naming
            entry = next((e for e in entries if e.path.strip() == self.path), None)
            if entry is None:
                self._reply(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY_BYTES:
                self._reply(413, {"error": "body too large"})
                return
            body = self.rfile.read(length) if length > 0 else b""
            secret = os.environ.get(entry.secret_env.strip(), "")
            if not verify_signature(secret, body, self.headers.get(SIGNATURE_HEADER)):
                self._reply(401, {"error": "bad signature"})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._reply(400, {"error": "body is not JSON"})
                return
            payload_json = json.dumps(payload, ensure_ascii=False)[:MAX_PAYLOAD_CHARS]
            try:
                if entry.action == "turn":
                    session_id = turn_runner(entry, payload_json)
                    self._reply(200, {"ok": True, "session_id": session_id})
                    return
                if ledger is None or owner_chat_id <= 0:
                    self._reply(500, {"error": "delivery is not configured"})
                    return
                ledger.enqueue(owner_chat_id, build_turn_text(entry.task, payload_json))
                self._reply(200, {"ok": True})
            except Exception as exc:  # noqa: BLE001 — the listener survives any entry
                log(f"⚠ Вебхук {entry.path} не обработан: {exc}")
                self._reply(500, {"error": "processing failed"})

        def _reply(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass  # the default per-request stderr noise stays off

    return WebhookHandler


def serve_webhooks(
    settings: Settings,
    *,
    turn_runner: Callable[[WebhookInEntry, str], str | None] | None = None,
    ledger: DeliveryLedger | None = None,
    log: Callable[[str], None] = lambda line: print(line, flush=True),
) -> None:
    """Run the listener; blocks until killed. Boot problems refuse to start."""
    config = settings.config.webhooks_in
    owner_chat_id = int(settings.config.telegram.owner_id or 0)
    problems = boot_problems(config, owner_chat_id)
    if problems:
        raise SystemExit("Вебхуки не запущены:\n" + "\n".join(f"  — {p}" for p in problems))
    if ledger is None:
        storage_dir = Path(settings.resolve_storage_path()).parent
        ledger = DeliveryLedger(storage_dir / "deliveries.json")
    runner = turn_runner or default_turn_runner
    handler = make_handler(config.entries, ledger, owner_chat_id, runner, log)
    server = ThreadingHTTPServer((config.host, config.port), handler)
    server.daemon_threads = True
    log(f"Вебхуки слушают {config.host}:{config.port}: {len(config.entries)} путь(ей)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
