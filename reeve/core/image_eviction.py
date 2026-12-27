"""Send-path image eviction: old attachments leave the request, not the dialog.

Every turn re-sends every earlier image: a serious vision dialog grows
its request linearly until it hits the provider's request cap — and pays
for every old screenshot on every call. The policy retires the OLDEST
images once the request would cross a real limit, in a batch.

Why a limit, not a keep-newest window: retiring an image rewrites a
message the provider has already cached, and the cache matches on an
exact prefix. A keep-N window retires one more image on every new one —
every turn becomes a full-prefix miss. Holding until the budget is
crossed, then retiring a batch, costs one slower turn per batch and
nothing below it.

The eviction works on a per-request copy: the transcript keeps every
image (the audit trail and the owner's storage lose nothing), a retired
image leaves a one-line stub so the model knows an image was there.
Sizes are measured from the base64 lengths — exact, no pixel decoding.
The per-turn caps (4 images × 5 MB) guarantee the current turn always
fits the budget, so "keep the current turn" is always satisfiable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from reeve.providers.base import ChatMessage

# A retired image says it was there — same discipline as the compressor's
# tool-prune marker.
EVICTION_MARKER = "[Изображение из старого хода опущено для экономии контекста]"

# Decoded image bytes allowed in one request (typical provider request cap
# ~32 MB; the headroom is for text). The current turn's cap (4 × 5 MB)
# always fits — see core/images.py.
DEFAULT_REQUEST_IMAGE_BUDGET = 24 * 1024 * 1024
# A hard count guard far above real use (provider caps sit at 100+); cost
# and bytes usually bind first.
DEFAULT_REQUEST_IMAGE_CAP = 50


@dataclass
class EvictionReport:
    """What this request shed (empty — nothing was touched)."""

    images: int = 0
    messages: int = 0
    bytes_before: int = 0
    bytes_after: int = 0

    def as_line(self) -> str:
        saved = (self.bytes_before - self.bytes_after) // (1024 * 1024)
        return (
            f"выселено {self.images} старых изображений из {self.messages} сообщений "
            f"(запрос полегчал на ~{saved} МБ)"
        )


@dataclass
class _Survey:
    images: int = 0        # every image in the request (the budget covers it all)
    total: int = 0         # decoded bytes of every image in the request
    slots: list[tuple[int, int, int]] = field(default_factory=list)  # (msg, part, size) — OLD ones only


def _survey(messages: list[ChatMessage], keep_from: int) -> _Survey:
    """Count EVERY image in the request (the budget covers the whole request),
    but offer as retireable only the ones BEFORE `keep_from` — the current
    turn's images are never offered."""
    result = _Survey()
    for index, message in enumerate(messages):
        images = message.images or []
        if not images:
            continue
        old = index < keep_from
        for part_index, part in enumerate(images):
            size = len(part.data) * 3 // 4  # exact decoded size from the base64 length
            result.images += 1
            result.total += size
            if old:
                result.slots.append((index, part_index, size))
    return result


def evict_stale_images(
    messages: list[ChatMessage],
    *,
    keep_from: int,
    byte_budget: int = DEFAULT_REQUEST_IMAGE_BUDGET,
    image_cap: int = DEFAULT_REQUEST_IMAGE_CAP,
) -> tuple[list[ChatMessage], EvictionReport]:
    """The request list with old images retired, or the same list untouched.

    `keep_from` protects the current turn: its images are never retired.
    Retirement goes oldest-first (message order, then part order) in one
    batch; changed messages are copies — the caller's transcript objects
    are never mutated. Returns `(messages, report)`; when nothing was
    shed the SAME list object comes back (no copies, no churn, the cache
    stays warm).
    """
    report = EvictionReport()
    if keep_from <= 0 or keep_from >= len(messages):
        return messages, report
    survey = _survey(messages, keep_from)
    report.bytes_before = survey.total
    if survey.images <= image_cap and survey.total <= byte_budget:
        report.bytes_after = survey.total
        return messages, report

    # Retire oldest-first until both budgets hold (one batch, not a trickle).
    retired: set[tuple[int, int]] = set()
    bytes_after = survey.total
    count_after = survey.images
    for msg_index, part_index, size in survey.slots:  # oldest first by construction
        if bytes_after <= byte_budget and count_after <= image_cap:
            break
        retired.add((msg_index, part_index))
        bytes_after -= size
        count_after -= 1

    rebuilt: list[ChatMessage] = []
    touched_messages = 0
    for index, message in enumerate(messages):
        parts = [part for p_index, part in enumerate(message.images or []) if (index, p_index) not in retired]
        if len(parts) == len(message.images or ()):
            rebuilt.append(message)
            continue
        touched_messages += 1
        update: dict = {"images": parts or None}
        if not parts and not (message.content or "").strip():
            # An image-only row keeps a stub: the model must know an image was there.
            update["content"] = EVICTION_MARKER
        rebuilt.append(message.model_copy(update=update))
    report.images = survey.images - count_after
    report.messages = touched_messages
    report.bytes_after = bytes_after
    return rebuilt, report
