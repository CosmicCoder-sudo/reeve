"""The `ask_owner` tool: a structured question to the owner mid-turn.

The clarify primitive from a bigger engine: the model may ask up to a
handful of choices plus a free answer instead of guessing. The UI lives
in a platform-provided callback (console prompt in interactive chat,
inline buttons in Telegram); where nobody can answer (oneshot, scheduled,
server without a UI) the tool honestly says so — the model must decide
autonomously and never invent the owner's reply. Asking is a free action
class: the guard has nothing to gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from reeve.tools.registry import Tool, json_object_schema

MAX_CHOICES = 4
# A choice the model decorated with this marker keeps the label on screen
# but the owner's answer comes back clean (presentation never leaks into
# the data the model works with).
_RECOMMENDED_MARKS = ("(Рекомендуется)", "(рекомендуется)", "(Recommended)")

# (question, choices) -> the owner's answer, or None when there was none
# (timeout / skipped). Absent callback = nobody to ask.
AskCallback = Callable[[str, list[str]], "str | None"]


def strip_recommended(text: str) -> str:
    lowered = str(text).casefold()
    for mark in _RECOMMENDED_MARKS:
        if lowered.endswith(mark.casefold()):
            return str(text)[: -len(mark)].rstrip()
    return str(text)


def _no_owner(mode: str) -> str:
    return (
        f"Некого спросить: режим «{mode}» — владельца нет и не будет до конца хода. "
        "Не выдумывайте его ответ: примите разумное решение из задачи и имеющихся "
        "данных, скажите в ответе, что вы решили и почему, и продолжайте."
    )


def _unanswered() -> str:
    return (
        "Владелец не ответил (время вышло или вопрос пропущен). Не приписывайте ему "
        "слов: продолжайте, решив сами, и отметьте в ответе, что решение ваше."
    )


def build_ask_owner_tool(mode: str, *, ask: AskCallback | None = None) -> Tool:
    """A tool bound to one entry point's ask callback (None = nobody there)."""

    def run(args: dict[str, Any], workdir: Path) -> str:
        del workdir
        question = str(args.get("question", "")).strip()
        if not question:
            return "Ошибка: пустой вопрос — сформулируйте, что именно нужно решить."
        raw_choices = args.get("choices")
        choices: list[str] = []
        if raw_choices is not None:
            if not isinstance(raw_choices, list):
                return "Ошибка: choices должен быть массивом строк."
            choices = [str(item).strip() for item in raw_choices if str(item).strip()]
            if len(choices) > MAX_CHOICES:
                return (
                    f"Ошибка: максимум {MAX_CHOICES} вариантов (свободный ответ есть "
                    "всегда). Оставьте самые важные или задайте несколько ask_owner."
                )
        if ask is None:
            return _no_owner(mode)
        answer = ask(question, choices)
        if answer is None or not str(answer).strip():
            return _unanswered()
        return f"Ответ владельца: {strip_recommended(str(answer).strip())}"

    return Tool(
        name="ask_owner",
        description=(
            "Задать владельцу вопрос по ходу дела: question — сам вопрос, "
            f"choices — до {MAX_CHOICES} коротких вариантов (можно без них, "
            "тогда ответ — произвольный текст; в диалоге и Telegram варианты "
            "показываются кнопками). Не выдумывайте ответ владельца: если спросить "
            "некого, инструмент скажет об этом — решайте сами и объясните выбор."
        ),
        parameters=json_object_schema(
            {
                "question": {"type": "string", "description": "Что уточнить у владельца"},
                "choices": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"До {MAX_CHOICES} вариантов ответа (необязательно)",
                },
            },
            ["question"],
        ),
        approval=lambda args, workdir: None,  # a question gates nothing — free
        run=run,
    )
