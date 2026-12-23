"""Telegram flood discipline: cooldown window, send classification, pacing.

Telegram's per-chat limits are the one thing a single-owner bot reliably
hits (chunked replies + typing + proactive notices). The mechanics here,
mirroring the reference adapter's:

- a 429 arms a per-chat cooldown window, persisted across restarts —
  during the window sends fail closed locally with the canonical
  `flood_control:<wait>` result and ZERO api calls (hitting the API into
  an active penalty only lengthens it);
- a flood wait ≤ 5 s sleeps inline and retries; a longer one hands the
  wait to the window instead of pinning the worker;
- send errors classify: FLOOD / LOST (may have landed — never resend in
  another shape) / SERVER_ERROR (same request, bounded retries) / LOCAL;
- an outbound pacing slot (~1 msg/s per chat) spreads sends and edits —
  Telegram counts them against one allowance.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

_FLOOD_WINDOW_CAP = 300.0  # never wait more than five minutes locally
_FLOOD_FILE = "telegram_flood_cooldown.json"
_RETRY_AFTER_RE = re.compile(r"retry after (\d+)", re.IGNORECASE)
# Messages (lowercased fragments) that mean the request MAY have reached
# Telegram — resending would risk a duplicate. (502/503 belong to the
# server-retry class: Telegram's own 5xx JSON is an honest "not sent".)
_LOST_FRAGMENTS = ("timed out", "timeout", "connection reset", "reset by peer",
                   "http 504", "broken pipe")
_SERVER_FRAGMENTS = ("http 500", "http 502", "http 503", "http 504",
                     "internal server error", "bad gateway", "service unavailable")


class SendVerdictKind(str, Enum):
    FLOOD = "flood"
    LOST = "lost"                # may have delivered — ambiguous
    SERVER_ERROR = "server"      # repeat the same request
    LOCAL = "local"              # refused client-side (bad chat, etc.)


@dataclass
class SendVerdict:
    kind: SendVerdictKind
    retry_after: float | None = None  # seconds, for FLOOD


def classify_send_error(exc: BaseException) -> SendVerdict:
    """One structured verdict for a failed Telegram send."""
    text = str(exc).lower()
    match = _RETRY_AFTER_RE.search(text)
    if "too many requests" in text or "flood" in text:
        seconds = float(match.group(1)) if match else None
        return SendVerdict(SendVerdictKind.FLOOD, retry_after=seconds)
    if any(fragment in text for fragment in _LOST_FRAGMENTS):
        return SendVerdict(SendVerdictKind.LOST)
    if any(fragment in text for fragment in _SERVER_FRAGMENTS):
        return SendVerdict(SendVerdictKind.SERVER_ERROR)
    return SendVerdict(SendVerdictKind.LOCAL)


class FloodWindow:
    """Per-chat cooldown deadlines, persisted across restarts."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._deadlines: dict[int, float] = {}
        self._load()

    def wait_for(self, chat_id: int) -> float:
        """Seconds left in the window; 0 = clear."""
        with self._lock:
            deadline = self._deadlines.get(int(chat_id), 0.0)
        remaining = deadline - time.time()
        return max(remaining, 0.0)

    def arm(self, chat_id: int, seconds: float) -> float:
        """Arm (or extend) the window, capped; returns the applied wait."""
        seconds = min(max(float(seconds), 0.0), _FLOOD_WINDOW_CAP)
        with self._lock:
            previous = self._deadlines.get(int(chat_id), 0.0)
            deadline = max(time.time() + seconds, previous)
            self._deadlines[int(chat_id)] = deadline
            self._save()
        return deadline - time.time()

    def chat_ids(self) -> list[int]:
        with self._lock:
            return list(self._deadlines)

    # ------------------------------------------------------------ internals

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            self._deadlines = {
                int(chat): float(deadline) for chat, deadline in data.items()
            }

    def _save(self) -> None:
        # Drop expired windows so the file does not grow forever.
        now = time.time()
        payload = {chat: deadline for chat, deadline in self._deadlines.items() if deadline > now}
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass


class SendPacer:
    """One outbound slot per chat (~1 msg/s): sends and edits share it.

    `wait` blocks up to the remaining slot time (the final answer is
    never gated longer than one slot); `try_acquire` is the non-blocking
    variant for interim edits — busy means skip the edit.
    """

    def __init__(self, interval: float = 1.0) -> None:
        self._interval = interval
        self._lock = threading.Lock()
        self._last: dict[int, float] = {}

    def wait(self, chat_id: int) -> float:
        """Wait for the slot; returns the time actually waited."""
        while True:
            with self._lock:
                now = time.monotonic()
                ready = self._last.get(int(chat_id), 0.0) + self._interval
                if ready <= now:
                    self._last[int(chat_id)] = now
                    return 0.0
                remaining = ready - now
            time.sleep(min(remaining, self._interval))

    def try_acquire(self, chat_id: int) -> bool:
        """Non-blocking: False = the slot is busy (skip an interim edit)."""
        with self._lock:
            now = time.monotonic()
            ready = self._last.get(int(chat_id), 0.0) + self._interval
            if ready > now:
                return False
            self._last[int(chat_id)] = now
            return True
