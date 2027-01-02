"""HTTP client for the reeve-cloud platform.

One class, five calls, injectable httpx transport for tests (same seam
as the provider layer). Every failure raises CloudError with an honest
message — the CLI prints it as the next step, never a bare traceback.
"""

from __future__ import annotations

from typing import Any

import httpx

REQUEST_TIMEOUT = 30.0


class CloudError(RuntimeError):
    """A cloud request failed; the message names the next step. `status`
    carries the HTTP status when the platform answered (None — the
    network itself failed), so callers can tell revocation from outage."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class CloudClient:
    """Base-URL client for one platform account device. The device token
    (when present) rides `Authorization: Bearer` on agent endpoints only;
    pairing calls deliberately run without it — there is no token yet."""

    def __init__(
        self,
        api_url: str,
        device_token: str = "",
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self.base_url = api_url.rstrip("/")
        self._token = device_token
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # ---------------------------------------------------------- pairing

    def pair_start(self, device_name: str) -> dict[str, Any]:
        """{code, pollToken, expiresIn} — code approved in the dashboard."""
        return self._post("/api/agent/pair/start", {"deviceName": device_name}, bearer=False)

    def pair_poll(self, poll_token: str) -> dict[str, Any]:
        """{status: pending|approved|expired, ...} — approved carries the token."""
        return self._get("/api/agent/pair/poll", params={"pollToken": poll_token}, bearer=False)

    # --------------------------------------------------- device (bearer)

    def sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Batch upsert of collected rows; platform answers {accepted: {...}}."""
        return self._post("/api/agent/sync", payload, bearer=True)

    def heartbeat(self) -> dict[str, Any]:
        return self._post("/api/agent/heartbeat", {}, bearer=True)

    def revoke(self) -> dict[str, Any]:
        return self._post("/api/agent/revoke", {}, bearer=True)

    # ------------------------------------------------------------- plumbing

    def _headers(self, *, bearer: bool) -> dict[str, str]:
        if bearer and self._token:
            return {"Authorization": f"Bearer {self._token}"}
        return {}

    def _post(self, path: str, payload: dict[str, Any], *, bearer: bool) -> dict[str, Any]:
        try:
            response = self._http().post(path, json=payload, headers=self._headers(bearer=bearer))
        except httpx.HTTPError as exc:
            raise CloudError(f"Сеть недоступна ({exc.__class__.__name__}) — повторите позже.") from exc
        return self._parse(path, response)

    def _get(self, path: str, *, params: dict[str, str] | None = None, bearer: bool = False) -> dict[str, Any]:
        try:
            response = self._http().get(path, params=params, headers=self._headers(bearer=bearer))
        except httpx.HTTPError as exc:
            raise CloudError(f"Сеть недоступна ({exc.__class__.__name__}) — повторите позже.") from exc
        return self._parse(path, response)

    def _parse(self, path: str, response: httpx.Response) -> dict[str, Any]:
        if response.status_code >= 400:
            detail = (response.text or "").strip()
            if len(detail) > 200:
                detail = detail[:200] + "…"
            raise CloudError(
                f"Платформа ответила {response.status_code} на {path}: {detail or 'без деталей'}",
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise CloudError(f"Платформа вернула не-JSON ответ на {path}.") from exc
        return data if isinstance(data, dict) else {}
