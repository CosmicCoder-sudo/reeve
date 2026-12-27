"""Fallback provider: the primary endpoint with a backup behind it.

When the primary fails with a rotatable kind (network, rate limit,
server error, empty response), the next call goes to the backup for a
cooldown window; afterwards the primary gets a probation call, and
success returns traffic to it permanently. Non-rotatable failures
(auth, refusal, an over-long prompt) re-raise immediately — switching
endpoints cannot fix those; the over-long prompt is the loop's compress
verdict to act on.

`model`/`provider_name` reflect whichever side actually served the last
call, so run reports and the desktop model menu stay honest about who
answered. Streams are passed through to the serving side: a failure in
the middle of a stream propagates (duplicating the already-emitted text
into a second attempt would be worse).

Every switch and every restore is recorded as a notice; the loop
consumes them after the turn and surfaces them in the run report.
"""

from __future__ import annotations

import time
from typing import Any

from reeve.providers.base import (
    ChatMessage,
    ProviderClient,
    ProviderError,
    ProviderResponse,
)
from reeve.providers.errors import ROTATE_KINDS, classify_error

DEFAULT_FALLBACK_COOLDOWN_SECONDS = 600.0


class FallbackProvider:
    """ProviderClient over (primary, fallback); both sides are fully built."""

    def __init__(
        self,
        primary: ProviderClient,
        fallback: ProviderClient,
        *,
        cooldown_seconds: float = DEFAULT_FALLBACK_COOLDOWN_SECONDS,
        clock: Any = time.monotonic,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._cooldown_seconds = max(float(cooldown_seconds), 0.0)
        self._clock = clock  # injectable for tests
        self._primary_down_since: float | None = None
        self._on_fallback_served = False
        # Failover notices for the run report: switches and restores.
        self._notices: list[dict[str, str]] = []

    # ------------------------------------------------------------ properties

    @property
    def _on_fallback(self) -> bool:
        if self._primary_down_since is None:
            return False
        return self._clock() - self._primary_down_since < self._cooldown_seconds

    @property
    def model(self) -> str:
        return self._fallback.model if self._on_fallback else self._primary.model

    @property
    def provider_name(self) -> str:
        return self._fallback.provider_name if self._on_fallback else self._primary.provider_name

    @property
    def last_rate_limit(self) -> dict[str, dict[str, float]] | None:
        """The serving side's own rate-limit snapshot (None when it reports none)."""
        serving, _ = self._sides()
        return getattr(serving, "last_rate_limit", None)

    # ------------------------------------------------------------- API

    def consume_failover_notices(self) -> list[dict[str, str]]:
        """Notices since the last call: the loop folds them into its report."""
        notices, self._notices = self._notices, []
        return notices

    def complete(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        on_delta: Any = None,
        on_reasoning: Any = None,
    ) -> ProviderResponse:
        serving, other = self._sides()
        restored = self._on_fallback_served and serving is self._primary
        try:
            response = serving.complete(messages, tools, stream=stream, on_delta=on_delta, on_reasoning=on_reasoning)
        except ProviderError as exc:
            classified = classify_error(exc)
            # Rotatable kinds switch to the backup; reaching this chain
            # already means the serving side's own retries are exhausted.
            if serving is self._primary and classified.kind in ROTATE_KINDS:
                self._primary_down_since = self._clock()
                self._on_fallback_served = True
                self._notices.append(
                    {"event": "failover", "to": self._fallback.provider_name,
                     "reason": classified.kind.value}
                )
                response = other.complete(
                    messages, tools, stream=stream, on_delta=on_delta, on_reasoning=on_reasoning
                )
            else:
                raise
        else:
            if serving is self._primary:
                self._primary_down_since = None  # probation passed
                if restored:
                    self._on_fallback_served = False
                    self._notices.append({"event": "restore", "to": self._primary.provider_name})
        return response

    # ------------------------------------------------------------ internals

    def _sides(self) -> tuple[ProviderClient, ProviderClient]:
        """(serving, other): on a healthy primary the fallback also takes
        the probation call on failure — on cooldown the sides swap."""
        if self._on_fallback:
            return self._fallback, self._primary
        return self._primary, self._fallback
