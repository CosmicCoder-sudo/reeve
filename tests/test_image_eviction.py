"""Send-path image eviction: old attachments leave the REQUEST once it
crosses the byte/count budget — in one batch, oldest first, with the
current turn always kept. The transcript keeps every image; a retired
one leaves a stub the model can read. Below the budget nothing is
touched (the provider's prompt cache stays warm)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402

from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.image_eviction import (  # noqa: E402
    DEFAULT_REQUEST_IMAGE_BUDGET,
    DEFAULT_REQUEST_IMAGE_CAP,
    EVICTION_MARKER,
    evict_stale_images,
)
from reeve.core.loop import AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.providers.base import ChatMessage, ImagePart  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


def part(kb: int) -> ImagePart:
    """An image whose decoded size is roughly `kb` kilobytes."""
    return ImagePart(media_type="image/png", data="A" * (kb * 1024 * 4 // 3))


def user_row(text: str, *images: ImagePart) -> ChatMessage:
    return ChatMessage(role="user", content=text, images=list(images) or None)


def text_row(text: str) -> ChatMessage:
    return ChatMessage(role="assistant", content=text)


def test_under_budget_the_same_list_is_returned_untouched():
    messages = [user_row("раз", part(100)), text_row("ответ"), user_row("два", part(100))]
    rebuilt, report = evict_stale_images(messages, keep_from=2)
    assert rebuilt is messages  # the very same object: no copies, no churn
    assert report.images == 0 and report.bytes_before == report.bytes_after


def test_over_byte_budget_the_oldest_leave_in_one_batch():
    # 45 MB decoded in the whole request (two old + the current turn), budget
    # 24 MB: the WHOLE request must fit — both old images leave in one batch.
    messages = [
        user_row("раз", part(15 * 1024), part(15 * 1024)),
        text_row("ответ"),
        user_row("два", part(15 * 1024)),  # current turn: protected
    ]
    rebuilt, report = evict_stale_images(
        messages, keep_from=2, byte_budget=DEFAULT_REQUEST_IMAGE_BUDGET
    )
    assert rebuilt is not messages
    assert report.images == 2  # one batch, not a trickle
    assert report.messages == 1
    first = rebuilt[0]
    assert first.images is None  # both old images are gone
    assert first.content == "раз"  # the text row keeps its text
    assert len(rebuilt[2].images) == 1  # the current turn is untouched
    # The transcript objects never mutate.
    assert len(messages[0].images) == 2


def test_the_budget_covers_the_whole_request_not_just_old_images():
    """The live-found boundary: old images alone sit under the budget while
    the request with the current turn crosses it — one old image still leaves."""
    # four old × 6 MB = 24 MB, current adds 6 MB: whole = 30 > 24, old alone fits.
    messages = [
        user_row("старый", part(6 * 1024), part(6 * 1024), part(6 * 1024), part(6 * 1024)),
        text_row("ответ"),
        user_row("текущий", part(6 * 1024)),
    ]
    rebuilt, report = evict_stale_images(
        messages, keep_from=2, byte_budget=DEFAULT_REQUEST_IMAGE_BUDGET
    )
    assert report.images == 1  # the oldest retires; 24 MB now fit
    assert len(rebuilt[0].images) == 3
    assert len(rebuilt[2].images) == 1


def test_an_image_only_row_keeps_a_stub():
    # A 30 MB image alone crosses the 24 MB budget; the row had no text.
    messages = [
        user_row("", part(30 * 1024)),
        text_row("ответ"),
        user_row("два", part(15 * 1024)),
    ]
    rebuilt, report = evict_stale_images(
        messages, keep_from=2, byte_budget=DEFAULT_REQUEST_IMAGE_BUDGET
    )
    assert report.images == 1
    assert rebuilt[0].images is None
    assert rebuilt[0].content == EVICTION_MARKER


def test_the_count_cap_retires_the_oldest_beyond_it():
    cap = 3
    messages = [
        user_row("a", part(1)),
        user_row("b", part(1)),
        user_row("c", part(1)),
        user_row("d", part(1)),
        user_row("e", part(1)),
        user_row("текущий", part(1)),
    ]
    rebuilt, report = evict_stale_images(messages, keep_from=5, image_cap=cap)
    assert report.images == 3  # six images, cap three: the three oldest leave
    assert rebuilt[0].images is None and rebuilt[1].images is None and rebuilt[2].images is None
    assert len(rebuilt[3].images) == 1 and len(rebuilt[4].images) == 1
    assert len(rebuilt[5].images) == 1  # the current turn is untouched
    assert report.messages == 3


def test_first_turn_has_nothing_to_retire():
    messages = [user_row("раз", part(30 * 1024)), text_row("ответ")]
    rebuilt, report = evict_stale_images(
        messages, keep_from=0, byte_budget=1
    )
    assert rebuilt is messages and report.images == 0


def test_the_retirement_frontier_only_advances():
    """Determinism: the same transcript sheds the same set twice — the cache
    pays once per batch, not per turn."""
    messages = [
        user_row("раз", part(15 * 1024), part(15 * 1024)),
        text_row("ответ"),
        user_row("два", part(15 * 1024)),
    ]
    first, r1 = evict_stale_images(messages, keep_from=2)
    second, r2 = evict_stale_images(messages, keep_from=2)
    assert [(m.images, m.content) for m in first] == [(m.images, m.content) for m in second]
    assert r1.images == r2.images
    # And a frontier that already holds keeps holding under a lower budget.
    third, r3 = evict_stale_images(
        [text_row("x"), text_row("y")], keep_from=5, byte_budget=DEFAULT_REQUEST_IMAGE_BUDGET
    )
    assert r3.images == 0


# ------------------------------------------------------------- the loop

def _loop(tmp_path) -> AgentLoop:
    registry = build_registry()
    return AgentLoop(
        provider=FakeProvider([assistant_text("раз"), assistant_text("два")]),
        registry=registry,
        gate=ApprovalGate(Mode.ONESHOT),
        storage=Storage(tmp_path / "test.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
    )


def test_the_loop_sends_old_images_evicted_and_keeps_the_transcript_whole(tmp_path):
    loop = _loop(tmp_path)
    loop._image_budget_bytes = 1024 * 1024  # tiny: an old image cannot survive
    big = part(4 * 1024)
    loop.run("ход один", images=[big])
    assert any(m.images for m in loop._transcript)  # the transcript keeps it
    second = loop.run("ход два", images=[part(1)])
    sent = loop._provider.calls[-1]
    old_rows = [m for m in sent if m.role == "user" and (m.content or "").startswith("ход один")]
    assert old_rows and old_rows[0].images is None
    # The row had text: no stub needed, the text stays as it was.
    assert old_rows[0].content == "ход один"
    current = [m for m in sent if m.role == "user" and "ход два" in (m.content or "")]
    assert current and len(current[0].images) == 1  # the current turn is intact
    assert any("выселено" in note for note in second.diagnostics)
    # And the note lands once per turn, not per call.
    assert sum(1 for note in second.diagnostics if "выселено" in note) == 1
    # The stored transcript still carries the original image.
    stored = loop._storage.get_messages(second.session_id)
    assert any(m.images for m in stored)
