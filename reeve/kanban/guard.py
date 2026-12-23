"""Kanban hardening: respawn guard, scheduled park, completion evidence.

Three pure-policy checks the dispatcher and the store lean on:

- respawn guard — before an auto-dispatch claim, decide "not now":
  a rate-limit cooldown, an infrastructure failure (spawn refused),
  an auth blocker, a recent success (unless deliberately re-queued), or
  a fresh handoff window — each reason names itself so the log explains
  the silence;
- scheduled park — a card parked with `SCHEDULED_UNTIL=<ISO8601>` waits
  for a moment, not a human; a near-miss spelling fails loudly instead
  of silently becoming an untimed park;
- completion evidence — a «done» whose prose references task ids that
  do not exist is refused: invented references are a known LLM failure
  mode, and the board is the place to catch them.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

_SCHEDULED_RE = re.compile(r"SCHEDULED_UNTIL=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})")
_TASK_REF_RE = re.compile(r"\bt_([0-9a-f]{6,8})\b")

# Curated blockers: an auth/quota failure parks the card until the
# operator clears it (the stamp is cleared by unblock). Deliberately
# no open `auth\w*` stem — it matched "authoring" and parked healthy
# cards in the reference implementation.
_AUTH_RE = re.compile(r"(401|403|unauthorized|api[- ]?key|квот|авторизац)", re.IGNORECASE)
_RATE_RE = re.compile(r"(429|rate limit|too many requests|лимит запросов)", re.IGNORECASE)
_INFRA_RE = re.compile(r"(воркер не запустился|spawn_failed|connection refused)", re.IGNORECASE)
_RECENT_SUCCESS_WINDOW = timedelta(hours=1)


def scheduled_until(text: str) -> datetime | None:
    """The park deadline from `SCHEDULED_UNTIL=<YYYY-MM-DDTHH:MM>`; None
    when absent. A near-miss spelling (SCHEDULED_UNTIL= скоро) raises —
    a silently untimed park is the failure mode this grammar exists to
    prevent."""
    if "SCHEDULED_UNTIL" not in text:
        return None
    match = _SCHEDULED_RE.search(text)
    if match is None:
        raise ValueError(
            "Метка SCHEDULED_UNTIL есть, но момент не распознан — ждётся "
            "SCHEDULED_UNTIL=ГГГГ-ММ-ДДTHH:ММ (например 2026-12-25T09:30)."
        )
    return datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M")


def respawn_decision(task: dict, runs: list[dict], *, now: datetime) -> str | None:
    """Why this ready card must NOT be re-spawned right now (None = go).

    Priority-ordered: the rate-limit cooldown is checked before auth so
    quota text does not park a card forever under the auth reason.
    """
    last_run = runs[-1] if runs else None
    error = str(last_run.get("summary") or "") if last_run else ""
    if last_run is not None and last_run.get("status") == "failed":
        if _RATE_RE.search(error):
            return "rate_limit_cooldown"
        if _INFRA_RE.search(error):
            return "infrastructure_cooldown"
        if _AUTH_RE.search(error):
            return "blocker_auth"
    if last_run is not None and last_run.get("status") == "done":
        finished = last_run.get("finished_at") or ""
        try:
            moment = datetime.strptime(finished[:16], "%Y-%m-%dT%H:%M")
        except ValueError:
            moment = None
        if moment is not None and now - moment < _RECENT_SUCCESS_WINDOW:
            return "recent_success"
    return None


def check_completion_evidence(summary: str, existing_ids: set[str]) -> None:
    """Refuse a «done» whose prose references tasks that do not exist.

    `t_<hex>` references in the summary must resolve to real cards;
    invented ones are a hallucination the board catches here.
    """
    for ref in _TASK_REF_RE.findall(summary):
        if f"t_{ref}" not in existing_ids:
            raise ValueError(
                f"Итог ссылается на несуществующую карточку t_{ref} — "
                "проверьте id: придуманные ссылки в итоге недопустимы."
            )
