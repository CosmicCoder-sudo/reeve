"""Telegram streaming drafts: the stream is the message (offline).

The Bot API is mocked (test_telegram harness); the provider streams in
several deltas via a MultiDeltaProvider on top of FakeProvider.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from fake_provider import FakeProvider, assistant_text  # noqa: E402
from test_telegram import make_gateway, make_settings, owner_message, wait_for  # noqa: E402

import reeve.gateways.telegram as tg  # noqa: E402
from reeve.approval import ApprovalGate, Mode  # noqa: E402
from reeve.core.loop import AgentLoop  # noqa: E402
from reeve.core.prompt import build_system_prompt  # noqa: E402
from reeve.providers.base import ChatMessage, ProviderResponse, ToolCallData, Usage  # noqa: E402
from reeve.storage import Storage  # noqa: E402
from reeve.tools import build_registry  # noqa: E402


def assistant_text_with_tool(text: str, call_id: str = "call_1") -> ProviderResponse:
    """An answer that also asks for a tool: the text streams, then the
    tool runs, then the turn continues."""
    return ProviderResponse(
        message=ChatMessage(
            role="assistant",
            content=text,
            tool_calls=[ToolCallData(id=call_id, name="read_file", arguments={"path": "нет-такого.txt"}, arguments_ok=False)],
        ),
        usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True),
        finish_reason="tool_calls",
    )


class MultiDeltaProvider(FakeProvider):
    """FakeProvider that streams each answer in several deltas."""

    def __init__(self, script, *, chunks: int = 3, **kwargs) -> None:
        super().__init__(script, **kwargs)
        self._chunks = chunks

    def complete(self, messages, tools=None, *, stream=False, on_delta=None, on_reasoning=None):
        item = super().complete(messages, tools, stream=False, on_delta=None, on_reasoning=on_reasoning)
        if stream and on_delta is not None and item.message.content:
            text = item.message.content
            size = max(len(text) // self._chunks, 1)
            for start in range(0, len(text), size):
                on_delta(text[start : start + size])
        return item


class FullFake:
    """Bot API mock capturing every method with its json payload."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method in ("sendDocument", "sendPhoto"):
            self.requests.append((method, {"multipart": True}))
        else:
            try:
                payload = json.loads(request.content.decode("utf-8") or "{}")
            except Exception:
                payload = {"multipart": True}
            self.requests.append((method, payload))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]

    def sends(self) -> list[str]:
        return [payload.get("text", "") for method, payload in self.requests if method == "sendMessage"]

    def edits(self) -> list[str]:
        return [payload.get("text", "") for method, payload in self.requests if method == "editMessageText"]


def make_stream_gateway(tmp_path, fake, provider, *, stream: bool = True):
    settings = make_settings(tmp_path)
    settings.config.telegram.stream = stream
    gateway, _ = make_gateway(tmp_path, fake, provider=provider, settings=settings)
    registry = build_registry()
    gateway._loop = AgentLoop(
        provider=provider,
        registry=registry,
        gate=ApprovalGate(Mode.INTERACTIVE, confirm=gateway.confirm),
        storage=Storage(tmp_path / "s.sqlite3"),
        system_prompt=build_system_prompt(tmp_path, registry),
        workdir=tmp_path,
        on_tool_event=gateway._on_stream_tool,
    )
    gateway._loop_built = True
    gateway._spawn(gateway._agent_worker)
    return gateway


LONG = "Это длинный ответ агента, который точно превысит порог черновика. " * 3  # ~200 chars


def test_draft_lands_once_and_reconciles_without_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "_DRAFT_EDIT_INTERVAL", 0.0)
    fake = FullFake()
    provider = MultiDeltaProvider([assistant_text(LONG)], chunks=3)
    gateway = make_stream_gateway(tmp_path, fake, provider)
    gateway._handle(owner_message("расскажи подробнее"))
    assert wait_for(lambda: gateway._ledger.due() == [] and len(fake.sends()) >= 1)
    time.sleep(0.2)  # let any late duplicate land; there must be none
    # the first flush is the prefix that crossed the 80-char threshold
    # (delta size = len//3; the second delta crosses 80)
    first_flush = (len(LONG) // 3) * 2
    assert fake.sends() == [LONG[:first_flush]]
    # the reconcile edit carries the exact final answer
    assert fake.edits()[-1] == LONG.rstrip()
    assert len(fake.sends()) == 1  # no duplicate final send


def test_tool_event_seals_segments(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "_DRAFT_EDIT_INTERVAL", 0.0)
    first = "Первый сегмент ответа до вызова инструмента. " * 3
    second = "Второй сегмент после инструмента, отдельным сообщением. " * 3
    provider = FakeProvider([assistant_text_with_tool(first), assistant_text(second)])
    fake = FullFake()
    gateway = make_stream_gateway(tmp_path, fake, provider)
    gateway._handle(owner_message("работай"))
    assert wait_for(lambda: gateway._ledger.due() == [] and len(fake.sends()) >= 2)
    assert fake.sends() == [first, second]  # segments are separate messages


def test_long_answer_deletes_preview_and_chunks(tmp_path):
    answer = "Очень длинный ответ. " * 250  # > one Telegram message

    fake = FullFake()
    provider = MultiDeltaProvider([assistant_text(answer)], chunks=2)
    gateway = make_stream_gateway(tmp_path, fake, provider)
    gateway._handle(owner_message("длинный ответ"))
    assert wait_for(lambda: "deleteMessage" in fake.methods())
    assert wait_for(lambda: len(fake.sends()) >= 2)
    assert "".join(fake.sends()).endswith(answer.rstrip()[-50:])


def test_stream_false_is_the_classic_path(tmp_path):
    answer = "Ответ без стриминга. " * 20

    fake = FullFake()
    provider = FakeProvider([assistant_text(answer)])
    gateway = make_stream_gateway(tmp_path, fake, provider, stream=False)
    gateway._handle(owner_message("вопрос"))
    assert wait_for(lambda: gateway._ledger.due() == [] and len(fake.sends()) >= 1)
    assert all(method != "deleteMessage" for method in fake.methods())
    # the loop strips the final text's tail — classic path, pre-existing
    assert "".join(fake.sends()) == answer.rstrip()


def test_deliverable_mention_cleaned_before_reconcile(tmp_path, monkeypatch):
    monkeypatch.setattr(tg, "_DRAFT_EDIT_INTERVAL", 0.0)
    report = tmp_path / "report.csv"
    report.write_text("id,sum\n1,100\n", encoding="utf-8")
    answer = f"Отчёт готов, смотрите файл {report} — там вся статистика по сделкам за месяц."

    fake = FullFake()
    provider = MultiDeltaProvider([assistant_text(answer)], chunks=2)
    gateway = make_stream_gateway(tmp_path, fake, provider)
    gateway._handle(owner_message("сделай отчёт"))
    assert wait_for(lambda: "sendDocument" in fake.methods())
    assert wait_for(lambda: any("📎" in text for text in fake.edits()))
    final_edit = [text for text in fake.edits() if "📎" in text][-1]
    assert str(report) not in final_edit  # cleaned mention, not the raw path


def test_armed_flood_skips_drafts_but_not_the_answer(tmp_path):
    answer = "Ответ при включённом флуд-окне. " * 6  # ~190 chars → draft eligible

    fake = FullFake()
    provider = MultiDeltaProvider([assistant_text(answer)], chunks=2)
    gateway = make_stream_gateway(tmp_path, fake, provider)
    gateway._flood.arm(42, 120)
    gateway._handle(owner_message("вопрос"))
    time.sleep(0.5)  # the turn runs; drafts must stay silent
    assert fake.sends() == []  # drafts never break the flood discipline
