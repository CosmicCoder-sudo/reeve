"""Local cloud credentials: the device token and sync cursors.

The token comes from the pairing flow (`reeve cloud login`) and is a
secret — it lives in a 0600 JSON file next to the database (the same
pattern as the MCP OAuth token cache). The file is per-device state;
the platform never receives it. Corrupt/missing file → unlinked, and
the honest next step is `reeve cloud login` again.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLOUD_FILENAME = "cloud.json"


@dataclass
class SyncCursors:
    """Per-source sync position: table cursors are the last collected
    autoincrement rowid (rows above it are collected next pass); notes
    are keyed by content hash instead — they are files, not tables."""

    sessions: int = 0
    messages: int = 0
    tool_events: int = 0
    turns: int = 0
    notes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions": self.sessions,
            "messages": self.messages,
            "toolEvents": self.tool_events,
            "turns": self.turns,
            "notes": dict(self.notes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SyncCursors:
        data = data if isinstance(data, dict) else {}
        notes = data.get("notes")
        return cls(
            sessions=int(data.get("sessions") or 0),
            messages=int(data.get("messages") or 0),
            tool_events=int(data.get("toolEvents") or 0),
            turns=int(data.get("turns") or 0),
            notes=dict(notes) if isinstance(notes, dict) else {},
        )


@dataclass
class CloudCredentials:
    """Everything the engine knows about its cloud device. `linked` is
    the single gate for sync — no token, no requests, ever."""

    api_url: str = ""
    device_token: str = ""
    device_id: str = ""
    device_name: str = ""
    account_email: str = ""
    # ISO timestamp of the last acknowledged sync; None — never synced.
    last_sync_at: str | None = None
    # ISO timestamp of the last platform check that answered 200
    # (`reeve/cloud/gatekeeper.py`); the offline grace window counts
    # from it. None — never validated.
    last_validated_at: str | None = None
    cursors: SyncCursors = field(default_factory=SyncCursors)

    @property
    def linked(self) -> bool:
        return bool(self.api_url and self.device_token)

    def to_dict(self) -> dict[str, Any]:
        return {
            "apiUrl": self.api_url,
            "deviceToken": self.device_token,
            "deviceId": self.device_id,
            "deviceName": self.device_name,
            "accountEmail": self.account_email,
            "lastSyncAt": self.last_sync_at,
            "lastValidatedAt": self.last_validated_at,
            "cursors": self.cursors.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CloudCredentials:
        data = data if isinstance(data, dict) else {}
        return cls(
            api_url=str(data.get("apiUrl") or ""),
            device_token=str(data.get("deviceToken") or ""),
            device_id=str(data.get("deviceId") or ""),
            device_name=str(data.get("deviceName") or ""),
            account_email=str(data.get("accountEmail") or ""),
            last_sync_at=data.get("lastSyncAt") or None,
            last_validated_at=data.get("lastValidatedAt") or None,
            cursors=SyncCursors.from_dict(data.get("cursors") or {}),
        )


def credentials_path(storage_path: str | Path) -> Path:
    """cloud.json lives next to the SQLite database (same state folder)."""
    return Path(storage_path).parent / CLOUD_FILENAME


def load_credentials(storage_path: str | Path) -> CloudCredentials:
    """Corrupt/missing/unreadable file → unlinked credentials (a fresh
    login is due); nothing here is worth failing the CLI over."""
    path = credentials_path(storage_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("deviceToken"):
            return CloudCredentials.from_dict(data)
    except (OSError, ValueError):
        pass
    return CloudCredentials()


def save_credentials(storage_path: str | Path, creds: CloudCredentials) -> None:
    """Atomic 0600 write: temp file, chmod, replace (no torn state)."""
    path = credentials_path(storage_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(creds.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def clear_credentials(storage_path: str | Path) -> None:
    try:
        credentials_path(storage_path).unlink()
    except OSError:
        pass
