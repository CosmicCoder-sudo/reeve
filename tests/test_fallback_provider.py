"""Fallback provider tests: switching, cooldown, honest model naming."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.providers.base import ProviderError  # noqa: E402
from reeve.providers.fallback import FallbackProvider  # noqa: E402


class TickingClock:
    """Monotonic clock stub: `advance` moves time forward in seconds."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_pair(*, primary_fails: int = 0, fallback_fails: int = 0):
    """Provider pair with padded scenarios — repeated calls must not exhaust them."""
    pad = [assistant_text("запасной")] * 6
    primary = FakeProvider(
        [ProviderError("первичный недоступен", retryable=True, kind="network")] * primary_fails
        + [assistant_text("основной")] * 6,
        model="main-model",
        provider_name="main",
    )
    fallback = FakeProvider(
        [ProviderError("запасной недоступен", retryable=True, kind="network")] * fallback_fails + pad,
        model="backup-model",
        provider_name="backup",
    )
    return primary, fallback


def test_primary_serves_when_healthy():
    primary, fallback = make_pair()
    provider = FallbackProvider(primary, fallback, clock=TickingClock())
    response = provider.complete([])
    assert response.message.content == "основной"
    assert provider.model == "main-model"
    assert provider.provider_name == "main"
    assert fallback.calls == []


def test_failure_switches_to_fallback_and_report_is_honest():
    primary, fallback = make_pair(primary_fails=1)
    provider = FallbackProvider(primary, fallback, clock=TickingClock())
    response = provider.complete([])
    assert response.message.content == "запасной"
    assert provider.model == "backup-model"
    assert provider.provider_name == "backup"


def test_cooldown_keeps_fallback_then_returns_to_primary():
    primary, fallback = make_pair(primary_fails=1)
    clock = TickingClock()
    provider = FallbackProvider(primary, fallback, cooldown_seconds=600, clock=clock)
    provider.complete([])  # primary fails once → cooldown starts
    assert provider.model == "backup-model"
    # Inside the window even a healthy primary is not tried first.
    response = provider.complete([])
    assert response.message.content == "запасной"
    clock.advance(601)
    response = provider.complete([])  # probation call to the primary
    assert response.message.content == "основной"
    assert provider.model == "main-model"


def test_primary_success_clears_the_cooldown():
    primary, fallback = make_pair(primary_fails=1)
    clock = TickingClock()
    provider = FallbackProvider(primary, fallback, cooldown_seconds=600, clock=clock)
    provider.complete([])  # switch
    clock.advance(601)
    provider.complete([])  # probation succeeds
    clock.advance(10)
    before = len(fallback.calls)
    provider.complete([])
    assert len(fallback.calls) == before  # fallback untouched on healthy primary


def test_fallback_failure_propagates():
    primary, fallback = make_pair(primary_fails=1, fallback_fails=1)
    provider = FallbackProvider(primary, fallback, clock=TickingClock())
    with pytest.raises(ProviderError):
        provider.complete([])


def test_fallback_fails_hard_during_cooldown_serves_after():
    """Backup down + primary down → error; after cooldown the primary is retried."""
    primary = FakeProvider(
        [
            ProviderError("раз", retryable=True, kind="network"),
            assistant_text("вернулся"),
        ],
        model="main-model",
        provider_name="main",
    )
    fallback = FakeProvider([ProviderError("два", retryable=True, kind="network")], model="backup-model", provider_name="backup")
    clock = TickingClock()
    provider = FallbackProvider(primary, fallback, cooldown_seconds=600, clock=clock)
    with pytest.raises(ProviderError):
        provider.complete([])  # both down: primary's error, then the backup's
    clock.advance(601)
    response = provider.complete([])  # probation call — the primary answers
    assert response.message.content == "вернулся"
    assert provider.model == "main-model"


def test_auth_error_does_not_switch_to_fallback():
    """An auth failure is not rotatable — switching endpoints cannot fix it."""
    primary, fallback = make_pair()
    primary._script = [ProviderError("ключ не принят", kind="auth")]
    provider = FallbackProvider(primary, fallback, clock=TickingClock())
    with pytest.raises(ProviderError):
        provider.complete([])
    assert fallback.calls == []  # the backup was never tried
    assert provider.consume_failover_notices() == []


def test_context_length_error_does_not_switch_to_fallback():
    """An over-long prompt propagates — the loop owns the compress verdict."""
    primary, fallback = make_pair()
    primary._script = [ProviderError("prompt too long", kind="context_length")]
    provider = FallbackProvider(primary, fallback, clock=TickingClock())
    with pytest.raises(ProviderError):
        provider.complete([])
    assert fallback.calls == []


def test_failover_and_restore_notices_are_recorded():
    """Switches and restores land in the notice list, consumed on demand."""
    primary, fallback = make_pair(primary_fails=1)
    clock = TickingClock()
    provider = FallbackProvider(primary, fallback, cooldown_seconds=600, clock=clock)
    provider.complete([])  # primary fails → failover notice
    notices = provider.consume_failover_notices()
    assert notices == [{"event": "failover", "to": "backup", "reason": "network"}]
    clock.advance(601)
    provider.complete([])  # probation succeeds → restore notice
    notices = provider.consume_failover_notices()
    assert notices == [{"event": "restore", "to": "main"}]
    assert provider.consume_failover_notices() == []  # consumed once
