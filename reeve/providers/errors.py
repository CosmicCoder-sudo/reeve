"""Error classification for provider failures.

Every provider exception is mapped once — to a kind and a verdict
(retry / rotate / fallback / compress / abort) — so neither the loop nor
the fallback chain string-matches error texts. The classification also
carries the server's own `Retry-After` hint, and `jittered_backoff`
supplies the wait time when there is none.
"""

from __future__ import annotations

import datetime
import email.utils
import random
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any


class ErrorKind(str, Enum):
    """What actually went wrong with the request."""

    NETWORK = "network"
    RATE_LIMIT = "rate_limit"
    AUTH = "auth"
    CONTEXT_LENGTH = "context_length"
    CONTENT_FILTER = "content_filter"
    SERVER = "server"
    EMPTY = "empty"
    # The stream started answering and then stopped (a stall, a cut
    # connection, the lifetime cap). Part of the answer was already shown —
    # sending the request again would duplicate it.
    STALLED = "stalled"
    UNKNOWN = "unknown"


class Verdict(str, Enum):
    """What the caller should do about it."""

    RETRY = "retry"          # same provider, wait and try again
    ROTATE = "rotate"        # let the fallback chain take the next call
    FALLBACK = "fallback"    # same as rotate; kept for report wording
    COMPRESS = "compress"    # the prompt is too long — squeeze and retry
    ABORT = "abort"          # no point retrying or switching (auth, refusal)


# Kinds worth a switch to the backup endpoint; everything else either
# retries in place or aborts outright. Reaching the fallback chain means
# the in-place retries are exhausted, so retryable kinds rotate too.
ROTATE_KINDS = frozenset({ErrorKind.NETWORK, ErrorKind.RATE_LIMIT, ErrorKind.SERVER, ErrorKind.EMPTY})

_VERDICTS: dict[ErrorKind, Verdict] = {
    ErrorKind.NETWORK: Verdict.RETRY,
    ErrorKind.RATE_LIMIT: Verdict.RETRY,
    ErrorKind.AUTH: Verdict.ABORT,
    ErrorKind.CONTEXT_LENGTH: Verdict.COMPRESS,
    ErrorKind.CONTENT_FILTER: Verdict.ABORT,
    ErrorKind.SERVER: Verdict.RETRY,
    ErrorKind.EMPTY: Verdict.FALLBACK,
    ErrorKind.STALLED: Verdict.ABORT,
    ErrorKind.UNKNOWN: Verdict.ABORT,
}

# Kinds that say "the provider is fine, the moment is bad": a wrapper may
# requeue the same turn, a scheduler may re-run the job.
TRANSIENT_KINDS = frozenset(
    {ErrorKind.NETWORK, ErrorKind.RATE_LIMIT, ErrorKind.SERVER, ErrorKind.STALLED}
)

# Body fragments (lowercased) that identify a too-long prompt regardless
# of the provider's wording.
_CONTEXT_PHRASES = (
    "context length",
    "context_length",
    "maximum context",
    "prompt is too long",
    "prompt too long",
    "too many tokens",
    "input tokens exceed",
    "превышена длина контекста",
)

# Body fragments of an outright refusal (content-policy rejections travel
# as 400s on several OpenAI-compatible endpoints).
_FILTER_PHRASES = (
    "content_filter",
    "content filtering",
    "blocked by policy",
    "flagged as violating",
)


@dataclass
class ClassifiedError:
    """The one structured description of a provider failure."""

    kind: ErrorKind
    verdict: Verdict
    retryable: bool
    retry_after: float | None  # seconds, from the server's hint
    message: str


def classify_error(exc: BaseException) -> ClassifiedError:
    """Map any exception to a ClassifiedError (never raises).

    ProviderError instances carry their own structured fields; anything
    else is judged by type and message text (transport errors → network,
    everything else → unknown).
    """
    from reeve.providers.base import ProviderError

    if isinstance(exc, ProviderError):
        kind = ErrorKind(getattr(exc, "kind", ErrorKind.UNKNOWN.value))
        if kind is ErrorKind.RATE_LIMIT and _VERDICTS[kind] is Verdict.RETRY:
            # A rate limit with a long server hint is not worth the wait —
            # rotate to the backup instead.
            retry_after = getattr(exc, "retry_after", None)
            verdict = Verdict.ROTATE if retry_after is not None and retry_after > _MAX_RETRY_WAIT else Verdict.RETRY
        else:
            verdict = _VERDICTS[kind]
        retryable = bool(getattr(exc, "retryable", False)) and verdict is Verdict.RETRY
        return ClassifiedError(
            kind=kind,
            verdict=verdict,
            retryable=retryable,
            retry_after=getattr(exc, "retry_after", None),
            message=str(exc),
        )
    if isinstance(exc, (ConnectionError, TimeoutError)):
        kind = ErrorKind.NETWORK
    else:
        kind = ErrorKind.UNKNOWN
    return ClassifiedError(
        kind=kind, verdict=_VERDICTS[kind], retryable=kind is ErrorKind.NETWORK,
        retry_after=None, message=str(exc),
    )


def kind_for_status(status: int, detail: str) -> ErrorKind:
    """ErrorKind from an HTTP status plus the response body fragment."""
    lowered = detail.lower()
    if any(phrase in lowered for phrase in _CONTEXT_PHRASES):
        return ErrorKind.CONTEXT_LENGTH
    if any(phrase in lowered for phrase in _FILTER_PHRASES):
        return ErrorKind.CONTENT_FILTER
    if status in (401, 403):
        return ErrorKind.AUTH
    if status == 429:
        return ErrorKind.RATE_LIMIT
    if status >= 500:
        return ErrorKind.SERVER
    return ErrorKind.UNKNOWN


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header: delay-seconds or an HTTP-date."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when is None or when.tzinfo is None:
            return None
        seconds = (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return seconds if seconds > 0 else None


# Reset spellings seen in the wild: "6m0s" / "1s" / "45s" durations
# (OpenAI-style), ISO-8601 instants (OpenRouter), plain seconds.
_DURATION_RE = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?")


def parse_rate_limit_reset(value: str | None) -> float | None:
    """Seconds until a rate-limit window resets, from its header spelling."""
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return max(float(value), 0.0)  # plain seconds
    except ValueError:
        pass
    try:
        import datetime as _datetime

        when = _datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=_datetime.timezone.utc)
        seconds = (when - _datetime.datetime.now(_datetime.timezone.utc)).total_seconds()
        return seconds if seconds > 0 else None
    except ValueError:
        pass
    match = _DURATION_RE.fullmatch(value)
    if not match:
        return None
    days, hours, minutes, seconds = (int(part) if part else 0 for part in match.groups())
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return float(total) if total > 0 else None


_MAX_RETRY_WAIT = 30.0
_BACKOFF_BASE = 1.5
_BACKOFF_CAP = 20.0
_JITTER_RATIO = 0.3


def jittered_backoff(
    attempt: int,
    *,
    base: float = _BACKOFF_BASE,
    cap: float = _BACKOFF_CAP,
    jitter_ratio: float = _JITTER_RATIO,
    rng: Any = random.uniform,
) -> float:
    """Decorrelated jittered backoff: exponential growth with a jitter band.

    `rng` is injectable for deterministic tests.
    """
    floor = base * (2**attempt)
    jitter = floor * jitter_ratio
    return min(cap, rng(floor - jitter, floor + jitter))


def wait_seconds(
    attempt: int,
    retry_after: float | None,
    *,
    cap: float = _MAX_RETRY_WAIT,
) -> float | None:
    """How long to wait before the retry: the server's hint, capped, or
    the jittered backoff. None — do not wait (hint too long: rotate)."""
    if retry_after is not None:
        if retry_after > cap:
            return None
        return retry_after
    return jittered_backoff(attempt)
