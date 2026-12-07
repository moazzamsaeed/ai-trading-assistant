"""Virtual parallel condor book — every real condor re-booked at a smaller size.

Added 2026-12-07 to run a $10k / 11ct book beside the $25k / 28ct one on the same
account without placing a second set of orders (same-strike condors would merge
into one broker position).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime

import pytest

from trademaster import scheduler
from trademaster.config import get_settings
from trademaster.reporting import format_parallel_book, scale_condor_outcome


def test_scale_is_linear_in_contracts():
    """#211: +$1,064 on 28ct → +$418 on 11ct."""
    o = scale_condor_outcome({"id": 211, "qty": 28, "realized": 1064.0}, 11)
    assert o["qty"] == 11
    assert o["realized"] == pytest.approx(418.0)


def test_unpriced_outcome_stays_unpriced():
    assert scale_condor_outcome({"id": 1, "qty": 28, "realized": None}, 11)["realized"] is None
    assert scale_condor_outcome({"id": 1, "qty": 0, "realized": 500.0}, 11)["realized"] is None


def test_block_shows_period_net_and_running_capital():
    period = [{"id": 211, "qty": 28, "realized": 1064.0}]
    since = [{"id": 210, "qty": 28, "realized": -2800.0}, *period]
    msg = format_parallel_book(period, since, period="2026-12-08", capital=10000,
                               contracts=11, since="2026-12-08")
    assert "Parallel $10,000 book" in msg
    assert "net $+418" in msg
    # (-2800 + 1064) × 11/28 = -682 → $9,318, -6.8%
    assert "$-682" in msg and "$9,318" in msg and "-6.8%" in msg


def test_no_trades_no_block():
    assert format_parallel_book([], [], period="p", capital=10000, contracts=11, since="s") == ""


def _condor(tid: int, pnl: float) -> dict:
    return {"id": tid, "credit": 38, "qty": 28,
            "closed_at": datetime(2026, 12, 8, 21, 0, tzinfo=UTC),
            "realized_pnl_usd": pnl, "exit_reason": "expired_settled"}


@pytest.fixture
def weekly(monkeypatch):
    out: list[str] = []

    async def _poster(text: str) -> None:
        out.append(text)

    def _run(condors, **book) -> str:
        import trademaster.db as db

        settings = get_settings().model_copy(update=book)
        monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
        monkeypatch.setattr(scheduler, "make_session_factory", lambda: (lambda: None))
        monkeypatch.setattr(db, "get_closed_directional_trades", lambda *a, **k: [])
        monkeypatch.setattr(db, "get_condor_trades", lambda *a, **k: condors)
        out.clear()
        asyncio.run(scheduler._weekly_summary_job(trade_poster=_poster))
        return out[0]

    return _run


def test_weekly_summary_carries_the_parallel_book(weekly):
    msg = weekly([_condor(212, 1120.0), _condor(213, -2800.0)],
                 condor_parallel_capital_usd=10000, condor_parallel_contracts=11,
                 condor_parallel_start=None)
    assert "Iron Condor" in msg                 # main book untouched
    assert "Parallel $10,000 book" in msg
    assert "net $-660" in msg                   # (1120 - 2800) × 11/28


def test_book_off_by_default(weekly):
    msg = weekly([_condor(212, 1120.0)], condor_parallel_capital_usd=0)
    assert "Parallel" not in msg


def test_book_not_started_yet(weekly):
    msg = weekly([_condor(212, 1120.0)], condor_parallel_capital_usd=10000,
                 condor_parallel_start=date(2099, 1, 1))
    assert "Parallel" not in msg
