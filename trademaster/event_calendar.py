"""Economic event blackout calendar.

On high-impact macro days (FOMC, CPI, NFP, major Fed speakers) intraday
options positions are exceptionally dangerous:
- 0DTE options can spike 5-10x on the announcement then collapse
- Spreads widen to 30-50% of mid immediately before the print
- IV crush after the event destroys premium even on correct direction

The blackout blocks new ENTRIES only — open positions are still monitored
and exited normally by the exit monitor.

Dates are hardcoded through 2027 and updated annually. Times are ET.
`is_blackout_day()` returns the event name if today is blacked out, else None.
"""

from __future__ import annotations

from datetime import date, timedelta

# 2026-2027 economic event blackout dates (ET calendar day).
# Sources: Fed calendar, BLS release schedule, CME FedWatch.
_BLACKOUT_DATES: dict[date, str] = {
    # FOMC decision days (second day of each meeting, 2 PM ET statement).
    # Source: federalreserve.gov/monetarypolicy/fomccalendars.htm, read
    # 2026-12-11. Apr/Oct/Dec were previously a week late (5/6, 11/4, 12/16),
    # so the condor traded the real 12-09 decision as a normal day.
    date(2026, 1, 28): "FOMC Decision",
    date(2026, 3, 18): "FOMC Decision",
    date(2026, 4, 29): "FOMC Decision",
    date(2026, 6, 17): "FOMC Decision",
    date(2026, 7, 29): "FOMC Decision",
    date(2026, 9, 16): "FOMC Decision",
    date(2026, 10, 28): "FOMC Decision",
    date(2026, 12, 9): "FOMC Decision",

    # CPI release days (BLS, usually 8:30 AM ET — market opens with massive gap)
    date(2026, 1, 14): "CPI Release",
    date(2026, 2, 11): "CPI Release",
    date(2026, 3, 11): "CPI Release",
    date(2026, 4, 10): "CPI Release",
    date(2026, 5, 13): "CPI Release",
    date(2026, 6, 11): "CPI Release",
    date(2026, 7, 15): "CPI Release",
    date(2026, 8, 12): "CPI Release",
    date(2026, 9, 10): "CPI Release",
    date(2026, 10, 14): "CPI Release",
    date(2026, 11, 12): "CPI Release",
    date(2026, 12, 10): "CPI Release",

    # NFP (Non-Farm Payrolls) — first Friday of each month, 8:30 AM ET
    date(2026, 1, 9):  "NFP Release",
    date(2026, 2, 6):  "NFP Release",
    date(2026, 3, 6):  "NFP Release",
    date(2026, 4, 3):  "NFP Release",
    date(2026, 5, 1):  "NFP Release",
    date(2026, 6, 5):  "NFP Release",
    date(2026, 7, 10): "NFP Release",
    date(2026, 8, 7):  "NFP Release",
    date(2026, 9, 4):  "NFP Release",
    date(2026, 10, 2): "NFP Release",
    date(2026, 11, 6): "NFP Release",
    date(2026, 12, 4): "NFP Release",

    # --- 2027 ---
    # FOMC decision days (the SECOND day of each two-day meeting, 2 PM ET
    # statement). Source: federalreserve.gov/monetarypolicy/fomccalendars.htm,
    # read 2026-12-11. Tentative until confirmed at the prior meeting.
    date(2027, 1, 27): "FOMC Decision",
    date(2027, 3, 17): "FOMC Decision",
    date(2027, 4, 28): "FOMC Decision",
    date(2027, 6, 9): "FOMC Decision",
    date(2027, 7, 28): "FOMC Decision",
    date(2027, 9, 15): "FOMC Decision",
    date(2027, 10, 27): "FOMC Decision",
    date(2027, 11, 17): "FOMC Decision",

    # CPI and NFP release days. Source: BLS release schedules
    # bls.gov/schedule/news_release/cpi.htm and .../empSit.htm, read 2026-12-07.
    # NOT derivable — the "first Friday" rule fails for NFP in practice (2027 has
    # Jan 8, the SECOND Friday). BLS revises these "as needed", usually about a
    # week ahead, so re-check before each release.
    date(2027, 1, 13): "CPI Release",
    date(2027, 2, 11): "CPI Release",
    date(2027, 3, 10): "CPI Release",
    date(2027, 4, 13): "CPI Release",
    date(2027, 5, 12): "CPI Release",
    date(2027, 6, 10): "CPI Release",
    date(2027, 7, 14): "CPI Release",
    date(2027, 8, 11): "CPI Release",
    date(2027, 9, 14): "CPI Release",
    date(2027, 10, 14): "CPI Release",
    date(2027, 11, 10): "CPI Release",
    date(2027, 12, 10): "CPI Release",

    date(2027, 1, 8):  "NFP Release",
    date(2027, 2, 5):  "NFP Release",
    date(2027, 3, 5):  "NFP Release",
    date(2027, 4, 2):  "NFP Release",
    date(2027, 5, 7):  "NFP Release",
    date(2027, 6, 4):  "NFP Release",
    date(2027, 7, 2):  "NFP Release",
    date(2027, 8, 6):  "NFP Release",
    date(2027, 9, 3):  "NFP Release",
    date(2027, 10, 8): "NFP Release",
    date(2027, 11, 5): "NFP Release",
    date(2027, 12, 3): "NFP Release",
    # ⚠️ 2028 CPI/NFP not yet published by BLS. coverage_gaps() flags them as
    # lapsed after 2027-12-10 / 2027-12-03 so this cannot go unnoticed.
}


def _election_days(start_year: int, end_year: int) -> dict[date, str]:
    """US federal election days: first Tuesday AFTER the first Monday in
    November, even-numbered years (2 U.S.C. 7).

    COMPUTED rather than hardcoded because the rule is exact — unlike the BLS
    releases, whose dates are published administratively and cannot be derived.
    So this event type never expires and needs no annual maintenance.

    Added 2026-10-04: Election Day 2024-11-05 was the single WORST day in the
    3.5-year backtest at -$29,095 on 28 contracts (and a tail day, R < -1), yet
    elections were not an event type at all. 2026-11-03 (midterms) was
    unprotected, with the FOMC decision landing the very next day.
    """
    out: dict[date, str] = {}
    for year in range(start_year, end_year + 1):
        if year % 2:
            continue  # federal general elections fall in even years only
        d = date(year, 11, 1)
        while d.weekday() != 0:  # advance to the first Monday
            d += timedelta(days=1)
        out[d + timedelta(days=1)] = "Election Day"
    return out


# Elections are merged in rather than listed above so the rule stays the single
# source of truth. Range is deliberately wide — it costs nothing and cannot drift.
_BLACKOUT_DATES.update(_election_days(2024, 2040))


def is_blackout_day(today: date | None = None) -> str | None:
    """Return the event name if today is a blackout day, else None."""
    if today is None:
        from trademaster.timeutils import today_et
        today = today_et()
    return _BLACKOUT_DATES.get(today)


def all_blackout_dates() -> dict[date, str]:
    """Return a copy of the full blackout calendar."""
    return dict(_BLACKOUT_DATES)


def coverage_end_by_event() -> dict[str, date]:
    """Last known date for EACH event type (FOMC / CPI / NFP separately).

    Per-type on purpose. The types are published by different bodies on
    different horizons — the Fed announces FOMC more than a year ahead while
    BLS publishes CPI/NFP roughly a year out — so a plain max() over the whole
    calendar reports healthy coverage off whichever type reaches furthest while
    the others have quietly run out.
    """
    out: dict[str, date] = {}
    for d, name in _BLACKOUT_DATES.items():
        if name not in out or d > out[name]:
            out[name] = d
    return out


def coverage_end() -> date:
    """The date the calendar stops being COMPLETE — the earliest per-type end."""
    return min(coverage_end_by_event().values())


def coverage_gaps(today: date | None = None) -> list[tuple[str, date]]:
    """Event types whose calendar has run out, as (name, last known date).

    The calendar is hand-maintained. Past a type's last entry `is_blackout_day`
    quietly returns None for every one of its days, so the blackout reads as ON
    while doing nothing — the same silent-failure shape that let the condor
    trade FOMC on 2026-09-16 for -$6,020. Callers must surface this rather than
    trust the enabled flag.
    """
    if today is None:
        from trademaster.timeutils import today_et
        today = today_et()
    return sorted((n, d) for n, d in coverage_end_by_event().items() if today > d)


def coverage_expired(today: date | None = None) -> bool:
    """True once ANY event type's calendar has run out."""
    return bool(coverage_gaps(today))


def upcoming_events(today: date | None = None, days: int = 10) -> list[tuple[date, str]]:
    """Macro events in the next `days` calendar days (inclusive of today),
    sorted by date. Feeds the premarket briefing so it can flag catalysts ahead
    (e.g. "CPI Wednesday, FOMC next week")."""
    if today is None:
        from trademaster.timeutils import today_et
        today = today_et()
    horizon = today + timedelta(days=days)
    return sorted(
        (d, name) for d, name in _BLACKOUT_DATES.items() if today <= d <= horizon
    )
