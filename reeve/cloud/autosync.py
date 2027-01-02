"""Background periodic sync while `reeve serve` runs.

Started only when the device is linked AND [cloud] auto_sync is on: a
daemon thread sleeps the configured interval and runs sync_once. A
failed tick logs one honest line and waits for the next — the agent
loop is never blocked, sync touches only local SQLite plus the
platform HTTP API.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from reeve.cloud.client import CloudError
from reeve.cloud.credentials import CloudCredentials, save_credentials
from reeve.cloud.sync import sync_once

FIRST_DELAY_SECONDS = 2.0


class CloudAutoSync:
    """Start/stop wrapper around one daemon thread; no-op when not linked
    or auto_sync is off (`start` decides, the caller stays dumb)."""

    def __init__(
        self,
        settings: Any,
        creds: CloudCredentials,
        *,
        log: Callable[[str], None] = lambda line: None,
        interval_seconds: float | None = None,
    ) -> None:
        self._settings = settings
        self._creds = creds
        self._log = log
        self._interval = float(interval_seconds or settings.config.cloud.sync_interval_minutes * 60)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._creds.linked and self._settings.config.cloud.auto_sync)

    def start(self) -> None:
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._loop, name="reeve-cloud-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        if not self._stop.wait(FIRST_DELAY_SECONDS):
            self._tick()
        while not self._stop.wait(self._interval):
            self._tick()

    def _tick(self) -> None:
        try:
            result = sync_once(self._settings, self._creds)
        except CloudError as exc:
            self._log(f"[cloud] синхронизация не удалась: {exc}")
            return
        save_credentials(self._settings.resolve_storage_path(), self._creds)
        if not result["skipped"]:
            counts = ", ".join(f"{name} {count}" for name, count in result["accepted"].items())
            self._log(f"[cloud] синхронизировано: {counts}")
