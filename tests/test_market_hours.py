"""Half-day session close — the condor's deadlines follow the real close, not 16:00."""

from contextlib import nullcontext
from datetime import UTC, date, datetime, time

import pytest

import agents.options.exit_monitor as em
from integrations.alpaca_client import MarketClock
from trademaster import market_hours as mh
from trademaster.timeutils import ET

HALF_DAY = date(2026, 12, 24)
NORMAL_DAY = date(2026, 12, 23)


@pytest.fixture(autouse=True)
def _clear_clock_cache():
    mh._from_clock.clear()
    yield
    mh._from_clock.clear()


def _clock(close_et: datetime, *, is_open: bool = True) -> MarketClock:
    now = datetime.now(UTC)
    return MarketClock(timestamp=now, is_open=is_open, next_open=now,
                       next_close=close_et.astimezone(UTC))


def test_normal_day_closes_at_1600_force_at_1545():
    assert mh.session_close(NORMAL_DAY) == time(16, 0)
    assert mh.force_close_after(NORMAL_DAY) == time(15, 45)
    # unchanged normal-day constant the rest of the code/tests rely on
    assert mh.force_close_after(NORMAL_DAY) == em.FORCE_CLOSE_AFTER


def test_known_half_days_close_at_1300_force_at_1245():
    for d in (date(2026, 11, 27), HALF_DAY, date(2027, 11, 26)):
        assert mh.session_close(d) == time(13, 0)
        assert mh.force_close_after(d) == time(12, 45)


def test_clock_next_close_overrides_static_list():
    """An early close Alpaca reports that the static list doesn't know about."""
    day = date(2027, 7, 2)
    assert mh.session_close(day) == time(16, 0)
    mh.note_clock(_clock(datetime(2027, 7, 2, 13, 0, tzinfo=ET)))
    assert mh.session_close(day) == time(13, 0)
    assert mh.force_close_after(day) == time(12, 45)


def test_closed_or_unusable_clock_is_ignored():
    day = date(2027, 7, 2)
    mh.note_clock(_clock(datetime(2027, 7, 2, 13, 0, tzinfo=ET), is_open=False))
    mh.note_clock(object())  # test double without the fields
    mh.note_clock(MarketClock(timestamp=datetime.now(UTC), is_open=True,
                              next_open=datetime.now(UTC),
                              next_close=datetime(2027, 7, 2, 13, 0)))  # naive
    assert mh.session_close(day) == time(16, 0)


def test_session_close_dt_for_entry_minutes_to_close():
    now = datetime(2026, 12, 24, 10, 0, tzinfo=ET)
    close = mh.session_close_dt(now)
    assert close == datetime(2026, 12, 24, 13, 0, tzinfo=ET)
    assert (close - now).total_seconds() / 60 == 180  # not 360 on a 16:00 clock


async def _force_flag(monkeypatch, now_et: datetime) -> bool:
    seen = {}

    async def fake_process(trade, **kw):
        seen["force"] = kw["force_close"]
        return {"trade_id": 1, "status": "held"}

    monkeypatch.setattr(em, "_open_iron_condor_trades", lambda _s: [object()])
    monkeypatch.setattr(em, "_process_one_condor_exit", fake_process)
    await em.run_exit_monitor(now=now_et.astimezone(UTC),
                              session_factory=lambda: nullcontext(None))
    return seen["force"]


async def test_exit_sweep_force_closes_at_1245_on_half_day(monkeypatch):
    assert await _force_flag(monkeypatch, datetime(2026, 12, 24, 12, 44, tzinfo=ET)) is False
    assert await _force_flag(monkeypatch, datetime(2026, 12, 24, 12, 45, tzinfo=ET)) is True


async def test_exit_sweep_still_waits_for_1545_on_normal_day(monkeypatch):
    assert await _force_flag(monkeypatch, datetime(2026, 12, 23, 12, 45, tzinfo=ET)) is False
    assert await _force_flag(monkeypatch, datetime(2026, 12, 23, 15, 45, tzinfo=ET)) is True
