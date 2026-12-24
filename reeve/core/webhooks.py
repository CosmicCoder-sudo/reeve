"""Outbound lifecycle webhooks: signed fire-and-forget POSTs.

Every agent lifecycle event (hooks' events plus session start/end)
POSTs a JSON body from a bounded queue to configured endpoints. One
daemon worker serves the queue; overflow drops the OLDEST entry first
(recent events matter more than stale ones); a slow or dead endpoint
costs the queue its slot and the turn nothing. The body is signed with
HMAC-SHA256 when `secret_env` names an env variable: the receiver
verifies `X-Reeve-Signature: sha256=<hex>` over the raw body.

Config-owned: entries live in config.toml — the owner opted in by
writing them, so no consent prompt (that stays for shell hooks).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Any

_QUEUE_MAX = 64
_FALLBACK_SECRET = object()  # a sentinel "no secret" marker


class WebhookDispatcher:
    """Owns the queue and the daemon worker; `emit` never blocks or raises."""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self._entries = [e for e in entries if str(e.get("url", "")).strip()]
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_QUEUE_MAX)
        self._dropped = 0
        self._sent = 0
        self._failed = 0
        if self._entries:
            worker = threading.Thread(target=self._serve, name="reeve-webhooks", daemon=True)
            worker.start()

    def __bool__(self) -> bool:
        return bool(self._entries)

    def emit(self, event: str, payload: dict[str, Any] | None = None) -> None:
        """Queue one event for every matching entry. Never blocks: on a
        full queue the OLDEST item is dropped to make room."""
        if not self._entries:
            return
        body = {
            "event": event,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **(payload or {}),
        }
        for entry in self._entries:
            events = entry.get("events") or []
            if events and event not in events:
                continue
            item = {"entry": entry, "body": body, "queued_at": time.monotonic()}
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                try:
                    self._queue.get_nowait()  # drop the oldest
                    self._dropped += 1
                except queue.Empty:
                    pass
                try:
                    self._queue.put_nowait(item)
                except queue.Full:
                    self._dropped += 1

    def close(self, timeout: float = 5.0) -> None:
        """Stop the worker after draining what fits in the timeout."""
        if not self._entries:
            return
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.05)
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    def stats(self) -> dict[str, int]:
        return {"sent": self._sent, "failed": self._failed, "dropped": self._dropped}

    # ------------------------------------------------------------ internals

    def _serve(self) -> None:
        import httpx

        client = httpx.Client(timeout=5.0)
        while True:
            item = self._queue.get()
            if item is None:
                return
            entry = item["entry"]
            url = str(entry["url"]).strip()
            timeout = max(1, min(60, int(entry.get("timeout_seconds", 5))))
            body = json.dumps(item["body"], ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json",
                       "X-Reeve-Event": str(item["body"].get("event", ""))}
            secret = self._secret(entry.get("secret_env", ""))
            if secret is not _FALLBACK_SECRET:
                digest = hmac.new(secret, body, hashlib.sha256).hexdigest()
                headers["X-Reeve-Signature"] = f"sha256={digest}"
            try:
                response = client.post(url, content=body, headers=headers, timeout=timeout)
                if response.status_code < 400:
                    self._sent += 1
                else:
                    self._failed += 1
            except Exception:  # noqa: BLE001 — fire-and-forget, never fatal
                self._failed += 1

    def _secret(self, env_name: str):
        name = str(env_name).strip()
        if not name:
            return _FALLBACK_SECRET
        value = os.environ.get(name, "")
        return value.encode("utf-8") if value else _FALLBACK_SECRET


def build_webhooks(settings: Any) -> WebhookDispatcher | None:
    """The loop's dispatcher from config (None when no usable entries)."""
    cfg = getattr(settings.config, "webhooks", None)
    if cfg is None or not cfg.enabled or not cfg.entries:
        return None
    dispatcher = WebhookDispatcher([e.model_dump() for e in cfg.entries])
    return dispatcher or None
