"""Fake provider for agent-loop tests: no network used.

A scenario is a list of ProviderResponse items (or exceptions) handed out
one per complete() call. repeat_last=True keeps returning the last item
forever — used to test the iteration limit.
"""

from __future__ import annotations

from typing import Any

from reeve.providers.base import ChatMessage, ProviderResponse, Usage


def assistant_text(text: str, usage: Usage | None = None) -> ProviderResponse:
    return ProviderResponse(
        message=ChatMessage(role="assistant", content=text),
        usage=usage or Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True),
        finish_reason="stop",
    )


def assistant_cut(text: str, usage: Usage | None = None) -> ProviderResponse:
    """An answer the output limit cut (finish_reason="length")."""
    return ProviderResponse(
        message=ChatMessage(role="assistant", content=text),
        usage=usage or Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True),
        finish_reason="length",
    )


def assistant_tool(
    name: str,
    arguments: dict[str, Any],
    call_id: str = "call_1",
    usage: Usage | None = None,
    arguments_ok: bool = True,
) -> ProviderResponse:
    from reeve.providers.base import ToolCallData

    return ProviderResponse(
        message=ChatMessage(
            role="assistant",
            content=None,
            tool_calls=[
                ToolCallData(id=call_id, name=name, arguments=arguments, arguments_ok=arguments_ok)
            ],
        ),
        usage=usage or Usage(input_tokens=10, output_tokens=5, total_tokens=15, reported=True),
        finish_reason="tool_calls",
    )


class FakeProvider:
    """Scenario-driven provider with the same interface as OpenAICompatProvider."""

    def __init__(
        self,
        script: list[ProviderResponse | Exception],
        *,
        model: str = "fake-model",
        provider_name: str = "fake",
        repeat_last: bool = False,
    ) -> None:
        self._script = script
        self._repeat_last = repeat_last
        self._index = 0
        self.model = model
        self.provider_name = provider_name
        # Every message list the loop sent on each call.
        self.calls: list[list[ChatMessage]] = []
        # The tool schemas of the last call (None = no tools offered).
        self.last_tools: list[dict] | None = None

    def complete(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        on_delta: Any = None,
        on_reasoning: Any = None,
    ) -> ProviderResponse:
        self.calls.append([m.model_copy(deep=True) for m in messages])
        self.last_tools = tools
        if self._index >= len(self._script):
            if self._repeat_last and self._script:
                item = self._script[-1]
            else:
                raise AssertionError("Сценарий фейкового провайдера исчерпан")
        else:
            item = self._script[self._index]
            self._index += 1
        if isinstance(item, Exception):
            raise item
        if stream and on_delta is not None and item.message.content:
            on_delta(item.message.content)  # emulating streamed output
        return item

    @property
    def last_messages(self) -> list[ChatMessage]:
        assert self.calls, "Провайдер ещё не вызывался"
        return self.calls[-1]
