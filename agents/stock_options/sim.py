"""Replay a trade plan on real historical prices — the scorer for model evaluation
and, later, the reward for training.

It follows the live engine exactly where it can:
  * the exit sweep runs every 5 minutes, 09:30 → close, and asks the same
    `plan_trigger()` the live engine uses (option-% and stock-price stops/targets,
    time exit);
  * anything still open on expiry day is sold at close − 15 min;
  * the plan is the model's entry plan only — mid-trade reviews need the model
    in the loop and are not replayed here.

Fills (Alpaca has no historical option quotes, so bid/ask = last trade ± half
the spread measured live by the quote recorder):
  * entry: limit ≥ ask → fills at the ask; mid ≤ limit < ask → fills at the
    limit; below the mid → no fill.
  * exit: at the bid (the live engine tries mid − ¼ spread first, then goes to
    market; the bid is the conservative end).
  * expiry day: a contract that has not printed for 30 min is valued at intrinsic.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from agents.stock_options.engine import EXPIRY_DAY_CLOSE_LEAD, plan_trigger
from trademaster.timeutils import ET, to_et

CHECK_EVERY = timedelta(minutes=5)
STALE_ON_EXPIRY = timedelta(minutes=30)
OPEN = time(9, 30)


@dataclass
class SimResult:
    filled: bool
    fill: float | None = None
    exit_px: float | None = None
    exit: str | None = None          # plan stop/target text, expiry_close, data_end
    exit_time: datetime | None = None
    pnl_pct: float = 0.0             # on the premium paid
    valid: bool = True               # False = the data ran out before the plan finished


def entry_fill(limit: float | None, mid: float, ask: float) -> float | None:
    if limit is None:
        limit = mid               # the live engine defaults a missing limit to the mid
    if limit >= ask:
        return ask
    if limit >= mid:
        return limit
    return None


def _last(times: list[datetime], vals: list[float], t: datetime):
    """Value of the last entry whose time ≤ t, with that time (or (None, None))."""
    i = bisect.bisect_right(times, t)
    return (vals[i - 1], times[i - 1]) if i else (None, None)


def simulate_plan(*, right: str, strike: float, expiry: date, t0: datetime,
                  limit: float | None, mid0: float, spread: float, plan: dict,
                  opt_path: list[tuple[datetime, float]],
                  stock_path: list[tuple[datetime, float]],
                  sessions: dict[date, time]) -> SimResult:
    """opt_path: (1-min bar CLOSE time, close) of the contract after t0.
    stock_path: (bar close time, close) for the underlying, same price basis as
    the strike. sessions: trading day → session close (ET) for every day the
    trade could be open. All datetimes are tz-aware."""
    half = spread / 2
    fill = entry_fill(limit, mid0, mid0 * (1 + half))
    if fill is None:
        return SimResult(filled=False, exit="no_fill")
    o_t = [p[0] for p in opt_path]
    o_v = [p[1] for p in opt_path]
    s_t = [p[0] for p in stock_path]
    s_v = [p[1] for p in stock_path]
    entry = Decimal(str(fill))
    day0 = to_et(t0).date()

    def done(px: float, why: str, at: datetime, *, at_bid: bool = True) -> SimResult:
        out = px * (1 - half) if at_bid else px
        return SimResult(filled=True, fill=fill, exit_px=round(out, 4), exit=why,
                         exit_time=at, pnl_pct=out / fill - 1)

    for day in sorted(d for d in sessions if day0 <= d <= expiry):
        close = datetime.combine(day, sessions[day], ET)
        c = datetime.combine(day, OPEN, ET)
        while c < close:
            c += CHECK_EVERY
            if c <= t0:
                continue
            px, px_t = _last(o_t, o_v, c)
            spot, _ = _last(s_t, s_v, c)
            if px is None:
                px = mid0                      # no print since entry: still worth the mid
            if day == expiry and c >= close - EXPIRY_DAY_CLOSE_LEAD:
                if spot is not None and (px_t is None or c - px_t > STALE_ON_EXPIRY):
                    intrinsic = max(0.0, spot - strike if right == "call" else strike - spot)
                    return done(intrinsic, "expiry_close", c, at_bid=intrinsic > 0)
                return done(px, "expiry_close", c)
            why = plan_trigger(plan=plan, right=right, entry=entry,
                               value=Decimal(str(px)), spot=spot, now=c)
            if why:
                return done(px, why, c)
    last_px = o_v[-1] if o_v else mid0
    r = done(last_px, "data_end", o_t[-1] if o_t else t0)
    r.valid = False      # contract stopped printing (or data ends) before the plan finished
    return r
