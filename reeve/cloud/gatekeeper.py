"""The authorization gate between reeve-cloud and `reeve serve`.

Product rule: the agent serves only after the device is authorized
through the platform — linked credentials (cloud.json) plus a passing
platform check. `validate()` fires a heartbeat: 200 → authorized; 401/
403 → the token was revoked, locked until a fresh login; network
failure → a linked device keeps serving for up to `[server]
cloud_grace_hours` since the last successful check (persisted as
`lastValidatedAt` in cloud.json), then locks with an honest reason.

A daemon watchdog re-checks hourly so a revoked token locks the server
within the hour, never blocking an agent turn on network I/O. The
dispatcher consults `authorized` per request — a plain boolean read.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from reeve.cloud.client import CloudClient, CloudError
from reeve.cloud.credentials import (
    CloudCredentials,
    clear_credentials,
    load_credentials,
    save_credentials,
)

# The startup probe must not stall `reeve serve` on a dead network.
VALIDATE_TIMEOUT_SECONDS = 6.0
# The watchdog cadence: a revocation locks the server within the hour.
WATCH_INTERVAL_SECONDS = 60 * 60


@dataclass
class GateSnapshot:
    """One honest answer about the authorization state, RPC-shaped."""

    required: bool
    authorized: bool
    reason: str  # ok | not_required | unlinked | revoked | grace | grace_expired | no_url
    account_email: str = ""
    device_id: str = ""
    cloud_url: str = ""
    last_validated_at: str | None = None
    grace_hours_left: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "required": self.required,
            "authorized": self.authorized,
            "reason": self.reason,
            "accountEmail": self.account_email,
            "deviceId": self.device_id,
            "cloudUrl": self.cloud_url,
            "lastValidatedAt": self.last_validated_at,
            "graceHoursLeft": self.grace_hours_left,
        }

    @property
    def message(self) -> str:
        """Russian user-facing text for the denial (RPC error / UI hint)."""
        if self.reason == "unlinked":
            return ("Требуется вход через Рив Облако — выполните `reeve cloud login` "
                    "или войдите из десктоп-приложения.")
        if self.reason == "revoked":
            return ("Доступ отозван на платформе — выполните `reeve cloud login` "
                    "заново, чтобы продолжить.")
        if self.reason == "grace_expired":
            return ("Платформа недоступна дольше льготного окна — "
                    "подключитесь к сети или проверьте адрес Рив Облако.")
        return "Требуется вход через Рив Облако."


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class CloudGatekeeper:
    """Validate-against-platform + hourly watchdog; one per serve process."""

    def __init__(
        self,
        settings: Any,
        *,
        log: Callable[[str], None] = lambda line: None,
        transport: Any = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._log = log
        self._transport = transport  # test seam, same as CloudClient's
        self._now = now  # test seam for the grace window
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pending: tuple[str, str, str] = ("", "", "")  # pollToken, api_url, device_name
        self._state = GateSnapshot(
            required=bool(settings.config.server.require_cloud),
            authorized=not settings.config.server.require_cloud,
            reason="not_required" if not settings.config.server.require_cloud else "unlinked",
        )

    # ------------------------------------------------------------- reading

    @property
    def authorized(self) -> bool:
        with self._lock:
            return self._state.authorized

    @property
    def state(self) -> GateSnapshot:
        with self._lock:
            return self._state

    def denial(self) -> CloudAuthRequired:
        with self._lock:
            return CloudAuthRequired(self._state)

    # ------------------------------------------------------------ validating

    def validate(self) -> GateSnapshot:
        """One full check against the current cloud.json + platform."""
        config = self._settings.config
        required = bool(config.server.require_cloud)
        if not required:
            return self._set(GateSnapshot(required=False, authorized=True, reason="not_required"))
        creds = load_credentials(self._settings.resolve_storage_path())
        if not creds.linked:
            return self._set(GateSnapshot(required=True, authorized=False, reason="unlinked"))
        client = CloudClient(
            creds.api_url,
            creds.device_token,
            transport=self._transport,
            timeout=VALIDATE_TIMEOUT_SECONDS,
        )
        try:
            client.heartbeat()
        except CloudError as exc:
            client.close()
            return self._set(self._on_check_failed(creds, exc))
        client.close()
        return self._set(self._on_check_ok(creds))

    def _on_check_ok(self, creds: CloudCredentials) -> GateSnapshot:
        creds.last_validated_at = _utc_now()
        save_credentials(self._settings.resolve_storage_path(), creds)
        return GateSnapshot(
            required=True,
            authorized=True,
            reason="ok",
            account_email=creds.account_email,
            device_id=creds.device_id,
            cloud_url=creds.api_url,
            last_validated_at=creds.last_validated_at,
        )

    def _on_check_failed(self, creds: CloudCredentials, exc: CloudError) -> GateSnapshot:
        if exc.status in (401, 403):
            # The platform itself rejected the token — a revoked device.
            return GateSnapshot(
                required=True,
                authorized=False,
                reason="revoked",
                account_email=creds.account_email,
                device_id=creds.device_id,
                cloud_url=creds.api_url,
                last_validated_at=creds.last_validated_at,
            )
        return self._grace_snapshot(creds)

    def _grace_snapshot(self, creds: CloudCredentials) -> GateSnapshot:
        """Platform unreachable: serve on while the grace window holds."""
        grace_hours = float(self._settings.config.server.cloud_grace_hours)
        stamp = creds.last_validated_at
        base: dict[str, Any] = {
            "required": True,
            "account_email": creds.account_email,
            "device_id": creds.device_id,
            "cloud_url": creds.api_url,
            "last_validated_at": stamp,
        }
        if not stamp:
            # Linked but never validated (e.g. hand-written cloud.json) —
            # the whole point of the gate is the platform's blessing.
            return GateSnapshot(authorized=False, reason="grace_expired", **base)
        try:
            age_hours = (self._now() - datetime.fromisoformat(stamp).timestamp()) / 3600.0
        except ValueError:
            return GateSnapshot(authorized=False, reason="grace_expired", **base)
        left = grace_hours - age_hours
        if left > 0:
            return GateSnapshot(authorized=True, reason="grace", grace_hours_left=round(left, 1), **base)
        return GateSnapshot(authorized=False, reason="grace_expired", grace_hours_left=0.0, **base)

    def _set(self, snapshot: GateSnapshot) -> GateSnapshot:
        with self._lock:
            changed = (
                self._state.authorized != snapshot.authorized
                or self._state.reason != snapshot.reason
            )
            self._state = snapshot
        if changed:
            verdict = "авторизован" if snapshot.authorized else f"ЗАКРЫТ ({snapshot.reason})"
            self._log(f"[cloud] гейт: {verdict}")
        return snapshot

    # -------------------------------------------------------------- pairing

    def pair_start(self, api_url: str, device_name: str) -> dict[str, Any]:
        """Ask the platform for a pairing code; the poll token stays here."""
        client = CloudClient(api_url, transport=self._transport)
        try:
            started = client.pair_start(device_name)
        finally:
            client.close()
        self._pending = (str(started.get("pollToken") or ""), api_url, device_name)
        return started

    def pair_poll(self) -> dict[str, Any]:
        """Thin platform passthrough; on approval the credentials land in
        cloud.json and an immediate validation opens the gate."""
        poll_token, api_url, _device_name = self._pending
        if not poll_token:
            return {"status": "expired"}
        client = CloudClient(api_url, transport=self._transport)
        try:
            status = client.pair_poll(poll_token)
        finally:
            client.close()
        if str(status.get("status") or "") != "approved":
            return status
        creds = CloudCredentials(
            api_url=api_url,
            device_token=str(status.get("deviceToken") or ""),
            device_id=str(status.get("deviceId") or ""),
            device_name=str(status.get("deviceName") or ""),
            account_email=str(status.get("accountEmail") or ""),
        )
        save_credentials(self._settings.resolve_storage_path(), creds)
        snapshot = self.validate()
        result = dict(status)
        result["authorized"] = snapshot.authorized
        result["reason"] = snapshot.reason
        return result

    def logout(self) -> dict[str, Any]:
        """Revoke best-effort and clear local credentials → gate locks."""
        creds = load_credentials(self._settings.resolve_storage_path())
        if creds.linked:
            client = CloudClient(creds.api_url, creds.device_token, transport=self._transport)
            try:
                client.revoke()
            except CloudError:
                pass  # the token dies locally anyway; TTL handles the rest
            finally:
                client.close()
        clear_credentials(self._settings.resolve_storage_path())
        self.validate()
        return {"authorized": self.authorized, "reason": self.state.reason}

    # -------------------------------------------------------------- watchdog

    def start_watchdog(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="reeve-cloud-gate", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(WATCH_INTERVAL_SECONDS):
            try:
                self.validate()
            except Exception as exc:  # noqa: BLE001 — the watchdog never dies
                self._log(f"[cloud] проверка гейта не удалась: {exc}")


class CloudAuthRequired(Exception):
    """Raised by the dispatcher for gated calls; carries the snapshot."""

    def __init__(self, snapshot: GateSnapshot) -> None:
        super().__init__(snapshot.message)
        self.snapshot = snapshot
