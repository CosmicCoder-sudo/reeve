"""Страж подтверждений: политика по классам действий (ARCHITECTURE.md).

Классы:
  * чтение/поиск в рабочей папке, веб-поиск, запись в рабочей папке — свободно;
  * доступ (чтение/запись) вне рабочей папки — подтверждение владельца
    в диалоге, запрет в безлюдных режимах (run -z, расписание).

Отключения стража нет — ни флагом, ни настройкой. Запрещённое действие
не валит ход: модель получает объяснение и может продолжить по-другому.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel


class Mode(str, Enum):
    """Режим запуска агента — определяет строгость стража."""

    INTERACTIVE = "interactive"  # reeve chat / Telegram: владелец рядом
    ONESHOT = "oneshot"          # reeve run -z: безлюдный режим
    SCHEDULED = "scheduled"      # расписание (M2): безлюдный режим


UNATTENDED_MODES = frozenset({Mode.ONESHOT, Mode.SCHEDULED})


class ApprovalNeed(BaseModel):
    """Опасное действие, требующее решения владельца."""

    title: str       # класс действия: «запись вне рабочей папки»
    description: str  # конкретика: путь, объём и т.п.


@dataclass(frozen=True)
class Verdict:
    """Решение стража. explanation — текст для модели при отказе."""

    allowed: bool
    explanation: str | None = None


# Функция подтверждения: текст действия → да/нет владельца.
ConfirmFn = Callable[[str], bool]


class ApprovalGate:
    """Единственная точка решения «можно ли это действие».

    Для интерактивного режима нужен `confirm` (вопрос в терминале);
    в тестах подставляется фейковая функция. Обойти страж нельзя:
    цикл агента проверяет каждое действие через `check`.
    """

    def __init__(self, mode: Mode, confirm: ConfirmFn | None = None) -> None:
        if mode is Mode.INTERACTIVE and confirm is None:
            raise ValueError("Интерактивному режиму нужна функция подтверждения")
        self._mode = mode
        self._confirm = confirm

    @property
    def mode(self) -> Mode:
        return self._mode

    def check(self, need: ApprovalNeed | None) -> Verdict:
        """need=None — свободное действие; иначе применяем политику режима."""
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
