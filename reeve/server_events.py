"""Per-session event ring: seq stamps + bounded replay for reconnects.

Every event frame gets a monotonic per-session `seq` at the single
record point; frames land in a bounded ring so a reconnecting client
(`chat.events_since {session_key, last_seen}`) gets everything newer
without a gap. A restart of the server bumps the ring's `epoch` (uuid):
a client that sees a foreign epoch resets its watermarks — the seqs are
not comparable across lifetimes. Oversized frames skip the ring but
still raise the watermark (the client refetches state instead of
painting a hole-y tail).
"""

from __future__ import annotations

import threading
import uuid
from collections import deque

RING_MAXLEN = 512
# Frames above this size are not stored (a 2000-char result is fine; a
# pasted megabyte is not) but the seq advances anyway.
_FRAME_MAX_CHARS = 8000


class EventRing:
    """Rings for every session key of this server process."""

    def __init__(self, maxlen: int = RING_MAXLEN) -> None:
        self._lock = threading.Lock()
        self._maxlen = maxlen
        self._rings: dict[str, dict] = {}

    def record(self, session_key: str, event: dict) -> int:
        """Stamp the event with the next seq and store it; returns the seq."""
        with self._lock:
            ring = self._rings.setdefault(
                session_key, {"epoch": uuid.uuid4().hex, "seq": 0, "events": deque(maxlen=self._maxlen)}
            )
            ring["seq"] += 1
            seq = ring["seq"]
            event["seq"] = seq
            if len(str(event)) <= _FRAME_MAX_CHARS:
                ring["events"].append(dict(event))
            return seq

    def since(self, session_key: str, last_seen: int) -> dict:
        """The replay window: events newer than last_seen (bounded)."""
        with self._lock:
            ring = self._rings.get(session_key)
            if ring is None:
                return {"events": [], "latest_seq": 0, "truncated": False, "epoch": ""}
            seq = ring["seq"]
            events = [e for e in ring["events"] if e.get("seq", 0) > last_seen]
            # Truncated: the client's watermark is older than the ring's
            # oldest kept frame — a full refetch is the honest answer.
            oldest = min((e.get("seq", 0) for e in ring["events"]), default=seq + 1)
            truncated = bool(ring["events"]) and last_seen < oldest - 1
            return {
                "events": events,
                "latest_seq": seq,
                "truncated": truncated,
                "epoch": ring["epoch"],
            }

    def snapshot(self, session_key: str) -> dict:
        """{latest_seq, epoch} for the poll payload."""
        with self._lock:
            ring = self._rings.get(session_key)
            if ring is None:
                return {"latest_seq": 0, "epoch": ""}
            return {"latest_seq": ring["seq"], "epoch": ring["epoch"]}

    def migrate(self, old_key: str, new_key: str) -> None:
        """Move a ring to a new key, keeping epoch and seq continuity.

        When a dialog's routing key materializes into the real session id,
        the ring migrates with it — a client that follows the session id
        keeps its watermark valid instead of facing an empty new ring.
        """
        if not old_key or old_key == new_key:
            return
        with self._lock:
            ring = self._rings.pop(old_key, None)
            if ring is None:
                return
            existing = self._rings.get(new_key)
            if existing is None:
                self._rings[new_key] = ring
            else:
                # The target already has frames: merge old into it, seqs
                # shift to stay monotonic.
                offset = existing["seq"]
                for event in ring["events"]:
                    offset += 1
                    event["seq"] = offset
                    existing["events"].append(event)
                existing["seq"] = offset
