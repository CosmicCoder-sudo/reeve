"""Fallback provider: the primary endpoint with a backup behind it.

When the primary fails (network, 429/5xx after its own retry), the next
call goes to the backup for a cooldown window; afterwards the primary
gets a probation call, and success returns traffic to it permanently.
This is the cheap version of a bigger engine's fallback chain: two
endpoints, one cooldown, no key rotation — enough for "DeepSeek лежит,
работаем через запасной".

`model`/`provider_name` reflect whichever side actually served the last
call, so run reports and the desktop model menu stay honest about who
answered. Streams are passed through to the serving side: a failure in
the middle of a stream propagates (duplicating the already-emitted text
into a second attempt would be worse).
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

    # ------------------------------------------------------------- API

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
        try:
            response = serving.complete(messages, tools, stream=stream, on_delta=on_delta, on_reasoning=on_reasoning)
        except ProviderError:
            if serving is self._primary:
                self._primary_down_since = self._clock()
            response = other.complete(
                messages, tools, stream=stream, on_delta=on_delta, on_reasoning=on_reasoning
            )
        else:
            if serving is self._primary:
                self._primary_down_since = None  # probation passed
        return response

    # ------------------------------------------------------------ internals

    def _sides(self) -> tuple[ProviderClient, ProviderClient]:
        """(serving, other): on a healthy primary the fallback also takes
        the probation call on failure — on cooldown the sides swap."""
        if self._on_fallback:
            return self._fallback, self._primary
        return self._primary, self._fallback
