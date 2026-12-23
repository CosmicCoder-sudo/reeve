"""Secret hygiene: known-secret redaction on every persistence seam.

The engine knows a handful of secrets (`.env` values, provider keys).
Whatever the model or a tool echoes back must not carry them into the
transcript, the database, the logs, or the owner's chat. Seams:

- the tool-result boundary (before a result enters the transcript —
  the provider request then only ever contains scrubbed text);
- persistence (transcript messages and the tool-event audit);
- chat egress (Telegram outbound) — fails closed: if redaction ever
  breaks, the literal «[redaction-unavailable]» goes out, not the text.

Detection is deliberately provider-shaped (reference-core style): exact
known values first, then prefix/shape regexes and assignment rules whose
key name carries a secret keyword — no generic entropy heuristic, so
«tokenizer: cl100k_base» and «Secretary of the Treasury» never match.
The owner's allowlist (`[security] allow`) spares specific strings that
merely look like secrets (test fixtures, documentation samples).
"""

from __future__ import annotations

import re

PLACEHOLDER = "[REDACTED]"
UNAVAILABLE = "[redaction-unavailable]"
# Minimum length for a value to be worth tracking: shorter strings
# collide with ordinary words and would corrupt the text.
MIN_SECRET_CHARS = 8
_SKIP_LITERALS = {"true", "false", "yes", "no", "on", "off", "null", "none"}

# Credential SHAPES worth masking even when the engine does not know the
# value: provider tokens pasted back, auth headers, cloud keys, key
# material. Every pattern is anchored on a literal prefix — cheap and
# honest about what it can and cannot see.
_SHAPE_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),                        # OpenAI-family
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),                    # GitHub tokens
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),                  # GitHub fine-grained
    re.compile(r"AKIA[0-9A-Z]{16}"),                              # AWS access key id
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),                       # Google API keys
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),                 # Slack tokens
    re.compile(r"hf_[A-Za-z0-9]{30,}"),                           # Hugging Face
    re.compile(r"eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}"),   # JWT
    re.compile(r"bot\d{6,}:[A-Za-z0-9_\-]{30,}"),                 # Telegram bot token
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),            # PEM header
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{20,}", re.IGNORECASE),  # auth headers
    re.compile(r"https?://[^\s/:@]+:[^\s/@]+@"),                  # user:pass in URLs
)
# Assignment rules: value masked when the KEY NAME carries a secret
# keyword (word-bounded: «tokenizer» and «Secretary» stay untouched).
_ASSIGN_KEYWORDS = r"(api[_-]?key|access[_-]?key|secret|token|password|passwd|credential|auth)"
_ASSIGN_PATTERNS = (
    re.compile(rf"\b[A-Za-z0-9_]*{_ASSIGN_KEYWORDS}[A-Za-z0-9_]*\s*[=:]\s*['\"]?[A-Za-z0-9/+=_\-]{{16,}}", re.IGNORECASE),
    re.compile(rf"\B--{_ASSIGN_KEYWORDS}[A-Za-z0-9_-]*[= ]['\"]?[A-Za-z0-9/+=_\-]{{16,}}", re.IGNORECASE),
)


def collect_secrets(*values: str | None) -> list[str]:
    """Candidate secret values from settings (env-loaded, already in memory)."""
    secrets: list[str] = []
    for value in values:
        if isinstance(value, str) and len(value) >= MIN_SECRET_CHARS:
            secrets.append(value)
    return secrets


class Redactor:
    """Bound redactor: the known values are fixed per process."""

    def __init__(self, known: list[str], allow: list[str] | None = None) -> None:
        # Longest first so overlapping known secrets mask fully.
        self._known = sorted({v for v in known if v}, key=len, reverse=True)
        self._allow = [item for item in (allow or []) if item]

    def _allowed(self, fragment: str) -> bool:
        return any(item and item in fragment for item in self._allow)

    def redact_text(self, text: str) -> str:
        """Mask known values, then shapes; fail closed on internal faults."""
        if not isinstance(text, str) or not text:
            return text
        try:
            out = text
            for secret in self._known:
                if secret in out and not self._allowed(secret):
                    out = out.replace(secret, PLACEHOLDER)
            for pattern in _SHAPE_PATTERNS:
                out = pattern.sub(lambda m: m.group(0) if self._allowed(m.group(0)) else PLACEHOLDER, out)
            for pattern in _ASSIGN_PATTERNS:
                def _mask_assign(match: re.Match[str]) -> str:
                    value_part = match.group(0)
                    if self._allowed(value_part):
                        return value_part
                    head = value_part[: value_part.rfind(_tail_value(value_part))]
                    return head + PLACEHOLDER

                out = pattern.sub(_mask_assign, out)
            return out
        except Exception:  # noqa: BLE001 — hygiene fails closed, never leaks
            return UNAVAILABLE


def _tail_value(matched: str) -> str:
    """The trailing value run of an assignment match (after the last
    separator of [:='\" ]) — the part the placeholder replaces."""
    cut = max(matched.rfind("="), matched.rfind(":"), matched.rfind(" "))
    return matched[cut + 1 :] if cut >= 0 else matched


_NULL = Redactor([])


def redact_text(text: str) -> str:
    """Shape-only redaction without known values (tests, one-off paths)."""
    return _NULL.redact_text(text)
