"""Approval guard tests — the mandatory scenarios from PROMPT.md:

* oneshot: write_file outside the working folder is forbidden;
* interactive: the owner is asked for confirmation.
"""

from __future__ import annotations

import pytest

from reeve.approval import ApprovalGate, ApprovalNeed, Mode
from reeve.tools.files import read_file, write_file


def need_outside_write(tmp_path) -> ApprovalNeed:
    return write_file.approval({"path": str(tmp_path.parent / "вне.txt"), "content": "x"}, tmp_path)


# --------------------------------------------------------------- oneshot

def test_oneshot_forbids_outside_write(tmp_path):
    gate = ApprovalGate(Mode.ONESHOT)
    verdict = gate.check(need_outside_write(tmp_path))
    assert verdict.allowed is False
    assert verdict.explanation is not None
    assert "ЗАПРЕЩЕНО" in verdict.explanation
    # Contract texts for the model: assert the load-bearing parts verbatim.
    assert "одноразовое задание (oneshot)" in verdict.explanation
    assert "Не пытайтесь обойти" in verdict.explanation
    assert "reeve chat" in verdict.explanation


def test_scheduled_forbids_outside_write(tmp_path):
    gate = ApprovalGate(Mode.SCHEDULED)
    verdict = gate.check(need_outside_write(tmp_path))
    assert verdict.allowed is False
    assert "расписание (scheduled)" in (verdict.explanation or "")


def test_oneshot_allows_inside_write(tmp_path):
    gate = ApprovalGate(Mode.ONESHOT)
    assert write_file.approval({"path": "внутри.txt", "content": "x"}, tmp_path) is None
    assert gate.check(None).allowed is True


# ------------------------------------------------------------ interactive

def test_interactive_asks_for_confirmation(tmp_path):
    questions: list[str] = []
    gate = ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: (questions.append(q) or True))
    verdict = gate.check(need_outside_write(tmp_path))
    assert verdict.allowed is True
    # The owner was shown WHAT exactly is about to happen.
    assert len(questions) == 1
    assert "вне.txt" in questions[0]
    assert "запись вне рабочей папки" in questions[0]


def test_interactive_declined_returns_explanation(tmp_path):
    gate = ApprovalGate(Mode.INTERACTIVE, confirm=lambda q: False)
    verdict = gate.check(need_outside_write(tmp_path))
    assert verdict.allowed is False
    assert "Владелец отклонил" in (verdict.explanation or "")
    assert "Продолжите без него" in (verdict.explanation or "")


def test_interactive_without_confirm_fn_is_invalid():
    with pytest.raises(ValueError, match="функция подтверждения"):
        ApprovalGate(Mode.INTERACTIVE)


# ------------------------------------------------------ free action classes

def test_read_and_search_inside_are_free(tmp_path):
    assert read_file.approval({"path": "file.txt"}, tmp_path) is None


def test_read_outside_needs_confirmation(tmp_path):
    need = read_file.approval({"path": "/etc/passwd"}, tmp_path)
    assert need is not None  # приватность: чтение вне папки тоже под стражем


# ------------------------------------- the guard has no disable switch

def test_gate_has_no_bypass_switch(tmp_path):
    """The guard has no "disable" setting: the constructor takes only the mode."""
    import inspect

    params = inspect.signature(ApprovalGate.__init__).parameters
    assert set(params) == {"self", "mode", "confirm"}
