"""Cron expressions: parse, match, compute the next run.

Standard 5-field format: `minute hour day-of-month month day-of-week`
with `*`, `*/step`, `a-b`, `a-b/step`, lists and single numbers. Weekdays
0–7 (0 and 7 are Sunday). Time is the machine's local time. No external
cron library — the supported subset is small and tested.

Vixie-cron day logic is honored: when BOTH day-of-month and day-of-week
are restricted, the day matches if EITHER matches; otherwise both fields
must match.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

_FIELD_NAMES = ("минуты", "часы", "дни месяца", "месяцы", "дни недели")
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_PART_RE = re.compile(r"^(?:\*|(?:\d+|\*|\d+-\d+)(?:/\d+)?)$")


@dataclass(frozen=True)
class CronExpr:
    """A parsed cron expression."""

    raw: str
    minutes: frozenset[int]
    hours: frozenset[int]
    months: frozenset[int]
    dom: frozenset[int]          # days of month
    dow: frozenset[int]          # days of week, Python numbering (Mon=0..Sun=6)
    dom_star: bool               # day-of-month field was `*`
    dow_star: bool               # day-of-week field was `*`


def parse_cron(expr: str) -> CronExpr:
    """Parse a 5-field cron expression; raises ValueError with a Russian message."""
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError(
            f"Некорректный cron «{expr}»: нужно 5 полей "
            f"(минуты часы дни-месяца месяцы дни-недели), получено {len(fields)}"
        )
    parsed = [
        _parse_field(raw, low, high, name)
        for raw, (low, high), name in zip(fields, _FIELD_RANGES, _FIELD_NAMES)
    ]
    minutes, hours, dom, months, dow_raw = parsed
    dow_py = frozenset(6 if v in (0, 7) else v - 1 for v in dow_raw)  # cron 0/7=Sunday → Python 6
    return CronExpr(
        raw=expr,
        minutes=minutes,
        hours=hours,
        months=months,
        dom=dom,
        dow=dow_py,
        dom_star=fields[2] == "*",
        dow_star=fields[4] == "*",
    )


def _parse_field(raw: str, low: int, high: int, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part or not _PART_RE.match(part):
            raise ValueError(f"Некорректный cron: поле «{name}» — не понимаю «{part}»")
        step = 1
        body = part
        if "/" in part:
            body, _, step_raw = part.partition("/")
            step = int(step_raw)
            if step < 1:
                raise ValueError(f"Некорректный cron: поле «{name}» — шаг должен быть ≥ 1")
        if body == "*":
            start, end = low, high
        elif "-" in body:
            start_raw, _, end_raw = body.partition("-")
            start, end = int(start_raw), int(end_raw)
        else:
            start = end = int(body)
        if not (low <= start <= high) or not (low <= end <= high) or start > end:
            raise ValueError(
                f"Некорректный cron: поле «{name}» — диапазон {start}–{end} вне {low}–{high}"
            )
        values.update(range(start, end + 1, step))
    return frozenset(values)


def matches(expr: CronExpr, moment: datetime) -> bool:
    """Does the (local, naive) moment satisfy the expression?"""
    if moment.minute not in expr.minutes or moment.hour not in expr.hours:
        return False
    if moment.month not in expr.months:
        return False
    dom_ok = moment.day in expr.dom
    dow_ok = moment.weekday() in expr.dow  # Python: Mon=0..Sun=6
    if expr.dom_star and expr.dow_star:
        day_ok = True
    elif expr.dom_star:
        day_ok = dow_ok
    elif expr.dow_star:
        day_ok = dom_ok
    else:
        day_ok = dom_ok or dow_ok
    return day_ok


def next_run(expr: CronExpr, after: datetime, horizon_days: int = 370) -> datetime | None:
    """First matching minute strictly after `after` (local, naive), or None."""
    moment = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = moment + timedelta(days=horizon_days)
    while moment < limit:
        if moment.month not in expr.months:
            # Jump to 00:00 of the first day of the next month.
            if moment.month == 12:
                moment = moment.replace(year=moment.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                moment = moment.replace(month=moment.month + 1, day=1, hour=0, minute=0)
            continue
        if not _day_matches(expr, moment):
            moment = (moment + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if moment.hour not in expr.hours:
            moment = (moment + timedelta(hours=1)).replace(minute=0)
            continue
        if moment.minute in expr.minutes:
            return moment
        moment += timedelta(minutes=1)
    return None


def _day_matches(expr: CronExpr, moment: datetime) -> bool:
    dom_ok = moment.day in expr.dom
    dow_ok = moment.weekday() in expr.dow
    if expr.dom_star and expr.dow_star:
        return True
    if expr.dom_star:
        return dow_ok
    if expr.dow_star:
        return dom_ok
    return dom_ok or dow_ok
