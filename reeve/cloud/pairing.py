"""Device pairing: `reeve cloud login` asks the platform for a short
code, the owner approves it in the web dashboard on any device, the CLI
polls until approved and keeps the device token locally (0600 file).

The platform stores only the token's hash — losing cloud.json means a
fresh login, never a security incident on the platform side.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from reeve.cloud.client import CloudClient, CloudError

POLL_INTERVAL_SECONDS = 2.0
PAIRING_TIMEOUT_SECONDS = 300.0

PromptFn = Callable[[str, str], None]


def pair_device(
    client: CloudClient,
    device_name: str,
    *,
    prompt: PromptFn,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    timeout: float = PAIRING_TIMEOUT_SECONDS,
) -> dict:
    """Run the flow to the end: return the approved payload
    {deviceToken, deviceId, deviceName, accountEmail}.

    `prompt(main, note)` shows the code and where to enter it (the CLI
    renders it); expiry and stall fail with an honest CloudError."""
    started = client.pair_start(device_name)
    code = str(started.get("code") or "")
    poll_token = str(started.get("pollToken") or "")
    expires_in = float(started.get("expiresIn") or PAIRING_TIMEOUT_SECONDS)
    if not code or not poll_token:
        raise CloudError("Платформа не выдала код связки — проверьте URL платформы.")
    prompt(
        f"Код связки: {code}",
        f"Откройте {client.base_url}/pair в браузере на любом устройстве, "
        "войдите и введите этот код.",
    )
    deadline = time.monotonic() + min(expires_in, timeout)
    while time.monotonic() < deadline:
        sleep(poll_interval)
        status = client.pair_poll(poll_token)
        state = str(status.get("status") or "")
        if state == "approved":
            return status
        if state == "expired":
            raise CloudError("Код связки истёк — запустите `reeve cloud login` ещё раз.")
    raise CloudError("Ожидание подтверждения истекло — код никто не ввёл.")
