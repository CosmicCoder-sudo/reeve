"""Usage report: per-day aggregation, top sessions, cost estimate."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from reeve.providers.base import ChatMessage
from reeve.storage import Storage
from reeve.usage import collect_usage, render_stats


def make_storage_with_turns(tmp_path: Path) -> Storage:
    storage = Storage(tmp_path / "u.sqlite3")
    sid_a = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    sid_b = storage.create_session(mode="chat", workdir=str(tmp_path), model="m", provider="p")
    storage.rename_session(sid_a, "Работа А")
    storage.rename_session(sid_b, "Дом Б")
    storage.add_message(sid_a, ChatMessage(role="user", content="первый"))
    storage.add_message(sid_b, ChatMessage(role="user", content="второй"))
    now = datetime(2026, 12, 23, 12, 0)

    def turn(session_id: str, day_offset: int, total: int) -> None:
        created = datetime(2026, 12, 23 - day_offset, 10, 0)
        storage._conn.execute(
            "INSERT INTO turns (session_id, input_tokens, output_tokens, total_tokens, "
            "api_calls, completed, exit_reason, seconds, created_at) "
            "VALUES (?, ?, ?, ?, 1, 1, 'final_text', 1.0, ?)",
            (session_id, int(total * 0.8), int(total * 0.2), total, created.isoformat(timespec="seconds")),
        )

    storage._conn.commit()
    turn(sid_a, 0, 1000)   # today, session A
    turn(sid_a, 0, 500)    # today, session A again → top
    turn(sid_b, 2, 300)    # two days ago, session B
    turn(sid_b, 9, 99000)  # outside the 7-day window
    storage._conn.commit()
    return storage


def test_window_top_sessions_and_totals(tmp_path):
    storage = make_storage_with_turns(tmp_path)
    stats = collect_usage(storage, days=7, now=datetime(2026, 12, 23, 12, 0))
    assert stats.totals["turns"] == 3
    assert stats.totals["total"] == 1800  # 1000 + 500 + 300; the 99000 turn is outside
    assert [day["date"] for day in stats.days] == ["2026-12-21", "2026-12-23"]
    assert stats.top_sessions[0]["session_id"] == stats.top_sessions[0]["session_id"]  # shape
    assert stats.top_sessions[0]["title"] == "Работа А"  # 1500 > 300
    storage.close()


def test_cost_estimate_when_prices_configured(tmp_path):
    storage = make_storage_with_turns(tmp_path)
    stats = collect_usage(
        storage, days=7, now=datetime(2026, 12, 23, 12, 0), prices=(2.0, 8.0)
    )
    # 1440 in / 360 out → 1440/1e6*2 + 360/1e6*8 = 0.00576
    assert stats.totals["cost_estimate_usd"] == 0.0058
    text = render_stats(stats)
    assert "≈$0.0058" in text
    storage.close()


def test_render_mentions_missing_prices(tmp_path):
    storage = make_storage_with_turns(tmp_path)
    text = render_stats(collect_usage(storage, days=7, now=datetime(2026, 12, 23, 12, 0)))
    assert "price_per_mtokens" in text
    storage.close()


def test_empty_period(tmp_path):
    storage = Storage(tmp_path / "empty.sqlite3")
    text = render_stats(collect_usage(storage, days=7, now=datetime(2026, 12, 23, 12, 0)))
    assert "Ходов за период нет" in text
    storage.close()
