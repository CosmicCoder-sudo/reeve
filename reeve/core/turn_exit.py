"""Exit-code taxonomy for one-shot runs (`reeve run`).

The process exit code encodes the outcome class so shell wrappers and
dispatchers can react without parsing stdout: 0 — completed; 130 —
interrupted by the owner; 75 (EX_TEMPFAIL) — a transient provider wall
(rate limit, timeout, overloaded backup) that a wrapper may requeue
without counting a failure; 78 (EX_CONFIG) — a terminal provider failure
(bad key, model gone) that requeuing cannot fix; 1 — everything else
(iteration limit, empty response, hook veto, guard refusals, crashes).
The JSON report gains the additive `exit_class` field with the same
verdict spelled out.
"""

from __future__ import annotations

from reeve.core.loop import (
    EXIT_CONTENT_FILTER,
    EXIT_EMPTY_RESPONSE,
    EXIT_FINAL_TEXT,
    EXIT_HOOK_VETO,
    EXIT_INTERRUPTED,
    EXIT_ITERATIONS_LIMIT,
    EXIT_LENGTH_LIMIT,
    EXIT_PROVIDER_ERROR,
    EXIT_SESSION_BUSY,
    LoopResult,
)
from reeve.core.estop import EXIT_ESTOP
from reeve.providers.errors import ErrorKind, TRANSIENT_KINDS

EX_TEMPFAIL = 75   # transient: a dispatcher may requeue
EX_CONFIG = 78     # terminal: requeuing cannot fix it
EX_FAILURE = 1
EX_INTERRUPTED = 130

# LoopResult.exit_reason → exit_class
_CLASSES = {
    EXIT_FINAL_TEXT: "ok",
    EXIT_ITERATIONS_LIMIT: "turn_incomplete",
    EXIT_EMPTY_RESPONSE: "empty_response",
    EXIT_LENGTH_LIMIT: "length_limit",
    EXIT_CONTENT_FILTER: "content_filter",
    EXIT_HOOK_VETO: "hook_veto",
    EXIT_INTERRUPTED: "interrupted",
    EXIT_SESSION_BUSY: "session_busy",
    EXIT_ESTOP: "estop",
}


def exit_class(result: LoopResult) -> str:
    """The outcome class of a finished turn (report field).

    The loop records the provider error's own kind when it has one; the
    text read below is the fallback for errors that arrived without one
    (the exception object is gone by the time the loop exits).
    """
    if result.exit_reason == EXIT_PROVIDER_ERROR:
        kind = getattr(result, "error_kind", "")
        if kind in TRANSIENT_KINDS:
            return "provider_transient"
        if kind == ErrorKind.AUTH.value:
            return "provider_terminal"
        text = (result.error or "").lower()
        # The provider's own retryable statuses (429, 5xx) read as
        # transient here too: a wrapper may requeue the same turn.
        if any(word in text for word in ("rate", "429", "timeout", "недоступна", "500", "502", "503", "504")):
            return "provider_transient"
        if any(word in text for word in ("401", "403", "ключ", "auth")):
            return "provider_terminal"
        return "provider_unknown"
    return _CLASSES.get(result.exit_reason, "failure")


def exit_code(result: LoopResult) -> int:
    """The process exit code for `reeve run`."""
    if result.completed:
        return 0
    if result.exit_reason == EXIT_INTERRUPTED:
        return EX_INTERRUPTED
    kind = exit_class(result)
    if kind == "provider_transient":
        return EX_TEMPFAIL
    if kind == "provider_terminal":
        return EX_CONFIG
    return EX_FAILURE
