"""Usage report: what the agent cost, aggregated from the turns table.

`reeve stats` — no model calls, one query pass: per-day token totals
for the last N days, the top sessions by spend, and the grand totals.
When the owner declared per-mtoken prices in config, the numbers get a
cost column (an estimate, labeled as such — provider invoices are the
truth).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any


@dataclass
class UsageStats:
    days: list[dict[str, Any]] = field(default_factory=list)  # {date, turns, input, output, total}
    top_sessions: list[dict[str, Any]] = field(default_factory=list)  # + title
    totals: dict[str, Any] = field(default_factory=dict)  # turns, input, output, total, cost
    cost_per_mtokens: tuple[float, float] | None = None  # (input, output) — when configured


def collect_usage(
    storage: Any,
    *,
    days: int = 7,
    now: datetime | None = None,
    prices: tuple[float, float] | None = None,
    top: int = 5,
) -> UsageStats:
    """Aggregate turns over the window; everything offline, one pass."""
    stats = UsageStats(cost_per_mtokens=prices)
    now = now or datetime.now()
    cutoff = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")

    rows = storage._conn.execute(
        "SELECT created_at, session_id, input_tokens, output_tokens, total_tokens "
        "FROM turns WHERE substr(created_at, 1, 10) >= ? ORDER BY created_at",
        (cutoff,),
    ).fetchall()

    by_day: dict[str, dict[str, int]] = {}
    by_session: dict[str, dict[str, int]] = {}
    totals = {"turns": 0, "input": 0, "output": 0, "total": 0}
    for row in rows:
        day = str(row["created_at"])[:10]
        bucket = by_day.setdefault(day, {"turns": 0, "input": 0, "output": 0, "total": 0})
        for key, value in (
            ("turns", 1),
            ("input", row["input_tokens"]),
            ("output", row["output_tokens"]),
            ("total", row["total_tokens"]),
        ):
            bucket[key] += value
        session_bucket = by_session.setdefault(
            str(row["session_id"]), {"turns": 0, "input": 0, "output": 0, "total": 0}
        )
        session_bucket["turns"] += 1
        session_bucket["input"] += row["input_tokens"]
        session_bucket["output"] += row["output_tokens"]
        session_bucket["total"] += row["total_tokens"]
        totals["turns"] += 1
        totals["input"] += row["input_tokens"]
        totals["output"] += row["output_tokens"]
        totals["total"] += row["total_tokens"]

    stats.days = [
        {"date": day, **by_day[day]}
        for day in sorted(by_day)
    ]
    session_rows = sorted(by_session.items(), key=lambda pair: -pair[1]["total"])[:top]
    for session_id, bucket in session_rows:
        title = ""
        try:
            title = storage.session_title(session_id)
        except Exception:  # noqa: BLE001 — a deleted session must not break the report
            title = ""
        stats.top_sessions.append({"session_id": session_id, "title": title, **bucket})

    totals_out = dict(totals)
    if prices is not None:
        in_price, out_price = prices
        totals_out["cost_estimate_usd"] = round(
            totals["input"] / 1_000_000 * in_price + totals["output"] / 1_000_000 * out_price, 4
        )
    stats.totals = totals_out
    return stats


def render_stats(stats: UsageStats) -> str:
    """The human text (Russian): per-day rows, top sessions, totals."""
    lines: list[str] = []
    if stats.days:
        lines.append("По дням:")
        for day in stats.days:
            lines.append(
                f"- {day['date']}: {day['turns']} ходов · "
                f"вх {day['input']:,} · вых {day['output']:,} · всего {day['total']:,}"
            )
    if stats.top_sessions:
        lines.append("Самые затратные сессии:")
        for session in stats.top_sessions:
            title = session["title"] or "(без названия)"
            lines.append(
                f"- {title[:48]} — {session['total']:,} токенов за {session['turns']} ходов"
            )
    totals = stats.totals
    if totals.get("turns") == 0:
        return "Ходов за период нет."
    line = (
        f"Всего за период: {totals['turns']} ходов · "
        f"вх {totals['input']:,} · вых {totals['output']:,} · всего {totals['total']:,}"
    )
    if totals.get("cost_estimate_usd") is not None:
        line += f" · ≈${totals['cost_estimate_usd']}"
    lines.append(line)
    if stats.cost_per_mtokens is None:
        lines.append("(цены не заданы — добавьте input/output_price_per_mtokens в [provider] для оценки в $)")
    return "\n".join(lines)
