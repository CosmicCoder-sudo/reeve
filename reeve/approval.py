"""The approval guard: an action-class policy (see ARCHITECTURE.md).

Classes:
  * read/search inside the working folder, web search, writes inside the
    working folder — free;
  * access (read/write) outside the working folder — owner confirmation
    in a dialog, refusal in unattended modes (run -z, scheduled).

The guard cannot be disabled — not by a flag, not by a setting. A refused
action does not break the turn: the model receives an explanation and can
carry on in a different way.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel


class Mode(str, Enum):
    """Agent run mode — determines how strict the guard is."""

    INTERACTIVE = "interactive"  # reeve chat / Telegram: the owner is present
    ONESHOT = "oneshot"          # reeve run -z: unattended mode
    SCHEDULED = "scheduled"      # schedule (M2): unattended mode


UNATTENDED_MODES = frozenset({Mode.ONESHOT, Mode.SCHEDULED})


class ApprovalNeed(BaseModel):
    """A risky action that requires the owner's decision."""

    title: str       # action class: "write outside the working folder"
    description: str  # specifics: path, size, etc.


@dataclass(frozen=True)
class Verdict:
    """Guard decision. explanation is the text handed to the model on refusal."""

    allowed: bool
    explanation: str | None = None


# Confirmation callback: action text → the owner's yes/no.
ConfirmFn = Callable[[str], bool]


class ApprovalGate:
    """The single decision point for "is this action allowed".

    Interactive mode needs `confirm` (a terminal question); tests inject
    a fake function. There is no way around the guard: the agent loop
    checks every action through `check`.
    """

    def __init__(self, mode: Mode, confirm: ConfirmFn | None = None) -> None:
        if mode is Mode.INTERACTIVE and confirm is None:
            raise ValueError("Интерактивному режиму нужна функция подтверждения")
        self._mode = mode
        self._confirm = confirm

    @property
    def mode(self) -> Mode:
        return self._mode

    def set_mode(self, mode: Mode) -> None:
        """Swap the policy mid-session (ACP set_mode): `ask` switches to
        owner confirmation, `refuse` to honest refusals like unattended
        modes. The gate itself never turns off."""
        if mode is Mode.INTERACTIVE and self._confirm is None:
            raise ValueError("Интерактивному режиму нужна функция подтверждения")
        self._mode = mode

    def check(self, need: ApprovalNeed | None) -> Verdict:
        """need=None means a free action; otherwise apply the mode policy."""
        if need is None:
            return Verdict(allowed=True)
        question = f"{need.title}: {need.description}"
        if self._mode is Mode.INTERACTIVE:
            if self._confirm is not None and self._confirm(question):
                return Verdict(allowed=True)
            return Verdict(
                allowed=False,
                explanation=(
                    f"Владелец отклонил действие — {question}. "
                    "Продолжите без него или предложите другой способ."
                ),
            )
        mode_name = "одноразовое задание (oneshot)" if self._mode is Mode.ONESHOT else "расписание (scheduled)"
        return Verdict(
            allowed=False,
            explanation=(
                f"ДЕЙСТВИЕ ЗАПРЕЩЕНО — {question}. "
                f"В безлюдном режиме ({mode_name}) это действие выполнять нельзя: "
                "оно требует явного подтверждения владельца. Не пытайтесь обойти "
                "запрет (например, другим инструментом или косвенным путём). "
                "Если без действия не обойтись, сообщите об этом в ответе и "
                "предложите владельцу сделать шаг в диалоговом режиме (reeve chat)."
            ),
        )
