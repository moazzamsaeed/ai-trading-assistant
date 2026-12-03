"""FILTER REVIEW on REAL option bars — is each condor entry filter earning its keep?

Replays EVERY session since Feb 2024 (start of Alpaca's historical OPRA bars) as
if no filter existed, then tags which filters WOULD have blocked it:

  * adx    — prior-day Wilder ADX(14) ≥ CONDOR_MAX_ADX (27). Computed exactly like
             live: indicators.adx() over the last 40 IEX daily bars before today.
  * vix    — VIX1D ≥ 35, derived from the REAL 10:00 ATM straddle (the engine's own
             fallback inversion; its primary is quoted IV, so it is validated below).
  * event  — FOMC/CPI/NFP blackout (2026 from trademaster.event_calendar; earlier
             years from scripts/backtest_event_blackout — CPI there may be ±1 day).

Every day is priced from REAL 15-min option bars of the four legs the engine would
have sold (strikes = spot ± 0.5·EM, EM = straddle/0.798, $5 wings) — not
Black-Scholes, which mis-prices intraday 0DTE theta. Live exit rules, approximated
at 15-min resolution:
  * entry credit = leg bar closes at 10:00 − $0.01
  * 1.5× stop (debit ≥ 2.5×credit), distance-aware: only while SPY is AT/through a
    short strike, and must hold for one full bar (stands in for the 180s de-bounce)
  * 15% daily cap ($3,750 on $25k)
  * optional flat $ profit target (0 = baseline hold-to-expiry)
  * 15:45 assignment close: SPY within 0.3% of / through a short → buy back at mark
  * else settle at intrinsic on the 16:00 close
Exits pay SLIP per share on the condor; reported at $0.04 and $0.08.

Validation section: replay vs the ACTUAL live trades (same day) — strike match and
P&L correlation — so the replay's trust level is stated, not assumed.

Usage: [REFRESH=1] .venv/bin/python -m scripts.backtest_condor_filter_review
(REFRESH is an env var, not a flag: backtest_strangle parses sys.argv on import.)
Cache: data/backtest_cache/filter_review/ (one JSON per session).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from alpaca.data.enums import DataFeed
from alpaca.data.requests import OptionBarsRequest, StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

import integrations.alpaca_client as ac
from agents.options.condor_engine import ATM_STRADDLE_K, K_SHORT, WING, YEAR_MIN
from scripts.backtest_event_blackout import event_name as hist_event
from trademaster import indicators
from trademaster.event_calendar import is_blackout_day

ET = ZoneInfo("America/New_York")
START = date(2024, 2, 1)
CACHE = Path("data/backtest_cache/filter_review")
CT = 28
CAPITAL = 25_000
DAILY_CAP = 0.15 * CAPITAL
STOP_MULT = 1.5
ASSIGN_BUF = 0.003
ADX_MAX, VIX_MAX = 27.0, 35.0
ENTRY_SLIP = 0.01
MIN_PX = 0.01                 # far-OTM wing that never printed ≈ a penny
# calendar-minute vs trading-minute annualization: live/straddle VIX1D ratio
# measured 2.31 (median, n=95 live days) — this constant is 2.313
IV_CAL = math.sqrt(365 * 1440 / YEAR_MIN)


def occ(d: date, right: str, strike: float) -> str:
    return f"SPY{d:%y%m%d}{right}{int(round(strike * 1000)):08d}"


def hhmm(ts: datetime) -> str:
    return ts.astimezone(ET).strftime("%H:%M")


# ----------------------------------------------------------------- data

def load_spy(start: date = START):
    """IEX 15-min RTH closes keyed by day/'HH:MM' (bar START label) + daily bars."""
    cl = ac._stock_client()
    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    intr = cl.get_stock_bars(StockBarsRequest(
        symbol_or_symbols="SPY", timeframe=TimeFrame(15, TimeFrameUnit.Minute),
        start=datetime(start.year, start.month, start.day, tzinfo=timezone.utc),
        end=end, feed=DataFeed.IEX)).data.get("SPY", [])
    path = defaultdict(dict)
    for b in intr:
        t = hhmm(b.timestamp)
        if "09:30" <= t <= "15:45":
            path[b.timestamp.astimezone(ET).date()][t] = float(b.close)
    daily = cl.get_stock_bars(StockBarsRequest(
        symbol_or_symbols="SPY", timeframe=TimeFrame(1, TimeFrameUnit.Day),
        start=datetime(start.year - 1, 9, 1, tzinfo=timezone.utc), end=end,
        feed=DataFeed.IEX)).data.get("SPY", [])
    daily = sorted((ac._to_bar(b) for b in daily), key=lambda b: b.timestamp)
    return path, daily


def prior_adx(day: date, daily) -> float | None:
    prior = [b for b in daily if b.timestamp.astimezone(ET).date() < day][-40:]
    v = indicators.adx(prior, period=14)
    return float(v) if v is not None else None


def opt_bars(symbols: list[str], day: date) -> dict[str, dict[str, float]]:
    cl = ac._options_client()
    start = datetime(day.year, day.month, day.day, 13, 0, tzinfo=timezone.utc)
    for attempt in range(6):
        try:
            r = cl.get_option_bars(OptionBarsRequest(
                symbol_or_symbols=symbols, timeframe=TimeFrame(15, TimeFrameUnit.Minute),
                start=start, end=start + timedelta(hours=9)))
            return {s: {hhmm(b.timestamp): float(b.close) for b in v} for s, v in r.data.items()}
        except Exception as e:  # noqa: BLE001 — 429s and transient errors
            if attempt == 5:
                raise
            time.sleep(2 + 3 * attempt if "429" in str(e) else 1 + attempt)
    return {}


def fetch_day(day: date, spot: float, refresh: bool, strikes=None) -> dict | None:
    """Cache {atm, vix1d, strikes, legs}. `strikes` overrides the engine's (live trades)."""
    tag = "live_" if strikes else ""
    f = CACHE / f"{tag}{day}.json"
    if f.exists() and not refresh:
        return json.loads(f.read_text())
    atm = round(spot)
    a = opt_bars([occ(day, "C", atm), occ(day, "P", atm)], day)
    c = a.get(occ(day, "C", atm), {}).get("09:45")
    p = a.get(occ(day, "P", atm), {}).get("09:45")
    if c is None or p is None:
        rec = {"skip": "no ATM 09:45 print"}
    else:
        straddle = c + p
        # Live VIX1D is Alpaca's quoted IV — CALENDAR-time annualized — fed into the
        # engine's trading-time EM formula, so live strikes/gate sit IV_CAL× wider
        # than a straddle inversion. Matching live means matching that.
        em = IV_CAL * straddle / ATM_STRADDLE_K
        vix1d = IV_CAL * 100 * straddle / (ATM_STRADDLE_K * spot * math.sqrt(360 / YEAR_MIN))
        if strikes is None:
            sp = round(spot - K_SHORT * em); sc = round(spot + K_SHORT * em)
            strikes = [sp - WING, sp, sc, sc + WING]
        lp, sp, sc, lc = strikes
        syms = [occ(day, "P", lp), occ(day, "P", sp), occ(day, "C", sc), occ(day, "C", lc)]
        rec = {"spot": spot, "straddle": straddle, "vix1d": vix1d, "strikes": strikes,
               "legs": opt_bars(syms, day), "syms": syms}
    f.write_text(json.dumps(rec))
    return rec


# ----------------------------------------------------------------- sim

TIMES = [f"{h:02d}:{m:02d}" for h in range(10, 16) for m in (0, 15, 30, 45)]  # 10:00..15:45


def leg_series(rec):
    """Forward-filled closes per leg on 09:45 + TIMES; None if a SHORT leg has no 09:45."""
    out = []
    for i, s in enumerate(rec["syms"]):
        bars = rec["legs"].get(s, {})
        last = bars.get("09:45")
        if last is None:
            if i in (1, 2):
                return None
            last = MIN_PX
        ser = [last]
        for t in TIMES:
            last = bars.get(t, last)
            ser.append(last)
        out.append(ser)
    return out


def simulate(rec, spot_path: dict, target_usd: float, slip: float, credit_override=None):
    """→ (pnl_usd, exit_reason) for 28ct, or None if unpriceable."""
    legs = leg_series(rec)
    if legs is None:
        return None
    lp, sp, sc, lc = rec["strikes"]
    lpx, spx, scx, lcx = legs
    mark = [spx[i] + scx[i] - lpx[i] - lcx[i] for i in range(len(spx))]
    credit = credit_override if credit_override is not None else mark[0] - ENTRY_SLIP
    if credit <= 0.02:
        return None
    mult = 100 * CT
    stop_lvl = credit * (1 + STOP_MULT)
    breach_prev = False
    # mark index i+1 is the bar labeled TIMES[i]; its close lands 15 min later
    for i, t in enumerate(TIMES):
        m = mark[i + 1]
        s = spot_path.get(t)
        pnl_close = (credit - m - slip) * mult
        if t == "15:45":
            break                                     # the 15:45-labelled bar closes at 16:00
        if target_usd and pnl_close >= target_usd:
            return pnl_close, "target"
        through = s is not None and (s <= sp or s >= sc)
        breach = m >= stop_lvl and through
        if breach and breach_prev:
            return pnl_close, "stop"
        breach_prev = breach
        if pnl_close <= -DAILY_CAP:
            return pnl_close, "daily_cap"
        if t == "15:30":                               # closes 15:45 → assignment check
            if s is not None and (s <= sp * (1 + ASSIGN_BUF) or s >= sc * (1 - ASSIGN_BUF)):
                return pnl_close, "assign_close"
    close = spot_path.get("15:45")
    if close is None:
        return None
    put_v = max(0.0, sp - close) - max(0.0, lp - close)
    call_v = max(0.0, close - sc) - max(0.0, close - lc)
    return (credit - put_v - call_v) * mult, "expiry"


# ----------------------------------------------------------------- report

def stats(xs):
    if not xs:
        return "   n=0"
    n = len(xs); w = sum(1 for x in xs if x > 0)
    return (f"n={n:3d}  win {100 * w / n:3.0f}%  total ${sum(xs):+9,.0f}  "
            f"avg ${sum(xs) / n:+6,.0f}  worst ${min(xs):+7,.0f}")


def event_for(d: date):
    return is_blackout_day(d) if d.year >= 2026 else hist_event(d)


def main():
    refresh = os.environ.get("REFRESH") == "1"
    CACHE.mkdir(parents=True, exist_ok=True)
    print("loading SPY bars…", flush=True)
    path, daily = load_spy()
    today = datetime.now(ET).date()
    days = sorted(d for d in path if START <= d < today and "09:45" in path[d] and "15:45" in path[d])

    def work(d):
        return d, fetch_day(d, path[d]["09:45"], refresh)
    print(f"fetching option bars for {len(days)} sessions (cached after first run)…", flush=True)
    recs = {}
    with ThreadPoolExecutor(4) as ex:
        for k, (d, r) in enumerate(ex.map(work, days)):
            recs[d] = r
            if k % 100 == 0:
                print(f"  {k}/{len(days)}", flush=True)

    rows = []
    for d in days:
        r = recs[d]
        if not r or "skip" in r:
            continue
        adx = prior_adx(d, daily)
        row = {"d": d, "vix1d": r["vix1d"], "adx": adx, "event": event_for(d),
               "strikes": r["strikes"], "band": r["strikes"][2] - r["strikes"][1]}
        row["blk_adx"] = adx is not None and adx >= ADX_MAX
        row["blk_vix"] = r["vix1d"] >= VIX_MAX
        row["blk_event"] = bool(row["event"])
        for tgt in (0, 600):
            for slip in (0.04, 0.08):
                res = simulate(r, path[d], tgt, slip)
                row[(tgt, slip)] = res
        if row[(0, 0.04)] is None:
            continue
        rows.append(row)
    print(f"\npriced sessions: {len(rows)} of {len(days)}  "
          f"({rows[0]['d']} → {rows[-1]['d']})\n")

    # ---- validation vs live fills
    validate(rows, path)

    for tgt in (0, 600):
        for slip in (0.04, 0.08):
            key = (tgt, slip)
            label = "BASELINE hold" if tgt == 0 else "$600 target"
            print(f"\n{'=' * 92}\n{label} · exit slip ${slip:.2f}/sh · 28ct\n{'=' * 92}")
            allowed = [r[key][0] for r in rows if not (r["blk_adx"] or r["blk_vix"] or r["blk_event"])]
            print(f"  ALL FILTERS ON (traded)   {stats(allowed)}")
            print(f"  NO FILTERS (every day)    {stats([r[key][0] for r in rows])}")
            for f in ("adx", "vix", "event"):
                blk = [r[key][0] for r in rows if r[f"blk_{f}"]]
                only = [r[key][0] for r in rows if r[f"blk_{f}"]
                        and not any(r[f"blk_{g}"] for g in ("adx", "vix", "event") if g != f)]
                print(f"  blocked by {f:5}          {stats(blk)}")
                print(f"     …ONLY by {f:5} (marginal) {stats(only)}")

    # ---- per-year robustness for the marginal blocks (baseline, $0.04)
    print(f"\n{'=' * 92}\nBY YEAR · marginal blocked days vs traded days · baseline · $0.04\n{'=' * 92}")
    for y in sorted({r["d"].year for r in rows}):
        yr = [r for r in rows if r["d"].year == y]
        tr = [r[(0, 0.04)][0] for r in yr if not (r["blk_adx"] or r["blk_vix"] or r["blk_event"])]
        print(f"  {y} traded       {stats(tr)}")
        for f in ("adx", "vix", "event"):
            only = [r[(0, 0.04)][0] for r in yr if r[f"blk_{f}"]
                    and not any(r[f"blk_{g}"] for g in ("adx", "vix", "event") if g != f)]
            print(f"  {y} only-{f:5}    {stats(only)}")

    # ---- threshold sweeps (other two filters held at live values)
    for tgt in (0, 600):
        print(f"\n{'=' * 92}\nADX THRESHOLD SWEEP · {'baseline' if tgt == 0 else '$600'} · "
              f"(VIX<35 + blackout kept)\n{'=' * 92}")
        for thr in (20, 23, 25, 27, 30, 33, 35, 40, 999):
            for slip in (0.04, 0.08):
                xs = [r[(tgt, slip)][0] for r in rows if not r["blk_vix"] and not r["blk_event"]
                      and not (r["adx"] is not None and r["adx"] >= thr)]
                print(f"  ADX<{thr if thr < 999 else '∞':>3}  slip {slip:.2f}  {stats(xs)}")
        print(f"\nVIX1D THRESHOLD SWEEP · {'baseline' if tgt == 0 else '$600'} · (ADX<27 + blackout kept)")
        for thr in (20, 25, 30, 35, 40, 50, 999):
            xs = [r[(tgt, 0.04)][0] for r in rows if not r["blk_adx"] and not r["blk_event"]
                  and r["vix1d"] < thr]
            print(f"  VIX1D<{thr if thr < 999 else '∞':>3}  slip 0.04  {stats(xs)}")

    # ---- ADX buckets: is the relationship monotonic?
    print(f"\n{'=' * 92}\nADX BUCKETS (VIX<35, no event) · baseline · $0.04\n{'=' * 92}")
    for lo, hi in ((0, 15), (15, 20), (20, 25), (25, 27), (27, 30), (30, 35), (35, 40), (40, 99)):
        xs = [r[(0, 0.04)][0] for r in rows if not r["blk_vix"] and not r["blk_event"]
              and r["adx"] is not None and lo <= r["adx"] < hi]
        print(f"  ADX {lo:2d}–{hi:2d}   {stats(xs)}")

    # ---- event split by type
    print(f"\n{'=' * 92}\nEVENT DAYS BY TYPE (ADX<27, VIX<35) · baseline · $0.04\n{'=' * 92}")
    by = defaultdict(list)
    for r in rows:
        if r["blk_event"] and not r["blk_adx"] and not r["blk_vix"]:
            by[r["event"].split()[0]].append(r[(0, 0.04)][0])
    for k, xs in sorted(by.items()):
        print(f"  {k:6}  {stats(xs)}")

    out = CACHE.parent / "filter_review_rows.json"
    out.write_text(json.dumps([{**{k: v for k, v in r.items() if isinstance(k, str)},
                                "d": str(r["d"]),
                                "pnl": {f"{t}_{s}": r[(t, s)] for t in (0, 600) for s in (0.04, 0.08)}}
                               for r in rows], default=str))
    print(f"\nper-day rows → {out}")


def validate(rows, path):
    """Replay vs the actual live condor trades on the same days."""
    c = sqlite3.connect("data/trademaster.db")
    live = {}
    for opened, pnl, extra in c.execute(
            "select opened_at, realized_pnl_usd, extra from trades "
            "where strategy='spy_0dte_ic' and realized_pnl_usd is not null and qty=28"):
        e = json.loads(extra or "{}")
        try:
            sp = float(e["short_put"][-8:]) / 1000; sc = float(e["short_call"][-8:]) / 1000
        except (KeyError, TypeError, ValueError):
            continue
        live[date.fromisoformat(opened[:10])] = (pnl, sp, sc)
    byd = {r["d"]: r for r in rows}
    pairs = [(d, live[d], byd[d]) for d in sorted(live) if d in byd]
    print(f"{'=' * 92}\nVALIDATION vs LIVE 28ct trades (n={len(pairs)})\n{'=' * 92}")
    if not pairs:
        print("  no overlap"); return
    dsp = [r["strikes"][1] - l[1] for _, l, r in pairs]
    dsc = [r["strikes"][2] - l[2] for _, l, r in pairs]
    exact = sum(1 for a, b in zip(dsp, dsc) if abs(a) <= 1 and abs(b) <= 1)
    print(f"  strikes within $1 of live: {exact}/{len(pairs)}  "
          f"(median Δput {statistics.median(dsp):+.1f}, Δcall {statistics.median(dsc):+.1f})")
    lv = [l[0] for _, l, _ in pairs]
    for key in ((0, 0.04), (600, 0.04)):
        rp = [r[key][0] for _, _, r in pairs]
        corr = statistics.correlation(lv, rp) if len(pairs) > 2 else float("nan")
        print(f"  replay {key}: total ${sum(rp):+,.0f} vs live ${sum(lv):+,.0f}  corr {corr:.2f}")


if __name__ == "__main__":
    main()
