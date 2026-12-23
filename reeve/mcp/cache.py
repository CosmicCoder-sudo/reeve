"""Schema snapshot cache for MCP servers: register tools without spawning.

A stdio server is external code — spawning it on every loop assembly
slows every dialog start and piles up child processes. After any
successful live `tools/list` the schemas land in a JSON snapshot next
to the database, keyed by a config fingerprint (command + args + cwd).
A fresh snapshot lets the next assembly register the tools WITHOUT
spawning; the first actual call spawns the server (the client already
respawns honestly on death). A missing or stale snapshot falls back to
the normal eager connect — nothing here can make a configured server
invisible.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

CACHE_VERSION = 1


def config_fingerprint(command: str, args: list[str], cwd: Path | None, url: str = "") -> str:
    """Stable fingerprint of the launch config: any change → stale cache.
    The url participates (a moved server invalidates its snapshot);
    headers deliberately do not — token rotation keeps cached schemas."""
    material = json.dumps(
        [command, list(args), str(cwd) if cwd else None, url], ensure_ascii=False
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


class McpSchemaCache:
    """One JSON file, one server per key; corrupt file → empty (rebuild)."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is None:
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                self._data = raw if isinstance(raw, dict) and raw.get("version") == CACHE_VERSION else {}
            except (OSError, ValueError):
                self._data = {}
        return self._data

    def get(self, server: str, fingerprint: str) -> list[dict[str, Any]] | None:
        """Cached tools list, or None when absent/stale (→ eager connect)."""
        entry = self._load().get("servers", {}).get(server)
        if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
            return None
        tools = entry.get("tools")
        return tools if isinstance(tools, list) and tools else None

    def put(self, server: str, fingerprint: str, tools: list[dict[str, Any]]) -> None:
        """Write-through after a live tools/list (atomic replace)."""
        data = self._load()
        servers = data.setdefault("servers", {})
        servers[server] = {
            "fingerprint": fingerprint,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tools": tools,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"version": CACHE_VERSION, "servers": servers}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        tmp.replace(self._path)
