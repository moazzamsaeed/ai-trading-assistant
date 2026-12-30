"""Session close time per trading day — so half days don't run on a 16:00 clock.

Until 2026-12-30 every condor deadline was hard-wired to a 16:00 close: the entry's
minutes-to-close (VIX1D + expected move) and the 15:45 force-close / assignment
leg-out. On a 13:00 half day (2026-12-24, #217) that leg-out would have fired ~3h
after the bell, leaving any breached short to be assigned over the holiday weekend.

`session_close(day)` returns that day's close in ET:
  1. The close Alpaca's market clock reported for `day` (`note_clock()`; the condor
     scheduler jobs already fetch the clock, and while the market is open its
     `next_close` IS today's close — no extra API call).
  2. A static list of known early closes, checked against Alpaca's calendar on
     2026-12-30 — covers a day before any clock has been seen.
  3. Otherwise 16:00.
Pure lookups: never raises, never touches the network.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from trademaster.logging import get_logger
from trademaster.timeutils import to_et

log = get_logger(__name__)

NORMAL_CLOSE = time(16, 0)

#: The force-close / assignment leg-out runs this long before the session close
#: (15:45 on a normal day — the long-standing FORCE_CLOSE_AFTER).
FORCE_CLOSE_LEAD = timedelta(minutes=15)

#: Known NYSE early closes. Alpaca's /v2/calendar for 2026-01-01..2027-12-31
#: listed exactly these on 2026-12-30. Extend when the 2028 calendar is out.
KNOWN_EARLY_CLOSES: dict[date, time] = {
    date(2026, 11, 27): time(13, 0),
    date(2026, 12, 24): time(13, 0),
    date(2027, 11, 26): time(13, 0),
}

_from_clock: dict[date, time] = {}


def session_close(day: date) -> time:
    """Close time (ET) of `day`'s regular session."""
    if day in _from_clock:
        return _from_clock[day]
    return KNOWN_EARLY_CLOSES.get(day, NORMAL_CLOSE)


def session_close_dt(now: datetime) -> datetime:
    """Today's session close as an ET datetime, for `now`'s ET date."""
    et = to_et(now)
    return datetime.combine(et.date(), session_close(et.date()), tzinfo=et.tzinfo)


def force_close_after(day: date) -> time:
    """Clock time (ET) at/after which the condor force-close sweep runs on `day`."""
    close = datetime.combine(day, session_close(day))
    return (close - FORCE_CLOSE_LEAD).time()


def note_clock(clock: object) -> None:
    """Record today's close from an Alpaca MarketClock while the market is open.

    Ignores anything it can't use (closed market, missing/naive next_close, a test
    double) — the static list and 16:00 default still apply."""
    try:
        if not getattr(clock, "is_open", False):
            return
        nc = getattr(clock, "next_close", None)
        if not isinstance(nc, datetime) or nc.tzinfo is None:
            return
        nc_et = to_et(nc)
        day, close = nc_et.date(), nc_et.time().replace(second=0, microsecond=0)
        if _from_clock.get(day) == close:
            return
        _from_clock[day] = close
        if close != NORMAL_CLOSE:
            log.info("session_close_early", day=str(day), close=close.isoformat())
    except Exception as e:  # noqa: BLE001 — a lookup aid, never fatal
        log.warning("session_close_note_failed", error=str(e))
