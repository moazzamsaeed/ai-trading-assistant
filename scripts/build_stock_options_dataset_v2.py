"""Dataset v2 — historical decision points for the AUTONOMOUS stock-options model.

v1 graded one fixed contract with fixed exits. The live model now picks expiry,
strike, size and its own exit plan, so v2 stores what it needs to SCORE ANY
CHOICE instead of a label:

  * the snapshot exactly as the live engine builds it, with an option menu built
    the way the live chain is: the first 8 expiries that actually trade within
    0–45 days (found by probing ATM contracts for prints), the 20 strikes nearest
    the money per right. Prices are the contract's last trade within 30 minutes,
    moved to the current stock price by its delta, ± half the spread measured by
    the live quote recorder for that ticker and expiry bucket.
  * the split (train / tune / test) by date — see agents/stock_options/research.
  * the trading calendar with early closes (data/datasets/stock_options_v2/sessions.json).

Outcomes are computed later by agents/stock_options/sim.py on real 1-minute
option prices for whatever contract and plan is being scored.

Decision times 10:02, 12:32, 14:32 ET (live scans run at :02 and :32).

Usage:
  .venv/bin/python -m scripts.build_stock_options_dataset_v2 [--split tune]
        [--tickers NVDA,MSFT] [--workers 8]
Output: data/datasets/stock_options_v2/samples_<split>.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from alpaca.trading.requests import GetCalendarRequest

import integrations.alpaca_client as ac
from agents.equities.scanner import equities_tickers
from agents.stock_options import research
from agents.stock_options.snapshot import MENU_EXPIRIES, build_snapshot
from integrations.alpaca_client import OptionQuote, build_occ_symbol
from scripts.build_stock_options_dataset import CACHE, Ctx, _fakes, _retry, market_ctx, opt_bars
from trademaster.options_math import delta_from_market_mid
from trademaster.timeutils import ET, to_et

OUT = Path("data/datasets/stock_options_v2")
DECISION_TIMES = (time(10, 2), time(12, 32), time(14, 32))
MAX_DTE = 45
PRINT_WINDOW = timedelta(minutes=45)
MAX_PRINT_AGE = timedelta(minutes=30)
CANDIDATES = 60     # nearest strikes probed per expiry/right; the menu keeps 20 that trade
HORIZON = timedelta(days=MAX_DTE + 7)     # stock data past the last sample, for scoring


def _write(path: Path, text: str) -> None:
    """Atomic: worker threads read the same cache files (3 decision times per day)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ----------------------------------------------------------------- calendar

def sessions(start: date, end: date) -> dict[date, time]:
    f = OUT / "sessions.json"
    if f.exists():
        got = {date.fromisoformat(k): time.fromisoformat(v)
               for k, v in json.loads(f.read_text()).items()}
        if got and min(got) <= start and max(got) >= end:
            return got
    cal = _retry(ac._trading_client().get_calendar,
                 GetCalendarRequest(start=start - timedelta(days=10), end=end))
    got = {c.date: c.close.time() for c in cal}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({k.isoformat(): v.isoformat() for k, v in sorted(got.items())}))
    return got


# ----------------------------------------------------------------- menu

def _steps_for(spot: float) -> list[float]:
    if spot < 30:
        return [0.5, 1.0]
    if spot < 100:
        return [0.5, 1.0, 2.5]
    if spot < 300:
        return [1.0, 2.5, 5.0]
    return [1.0, 2.5, 5.0, 10.0]   # QQQ lists $1 strikes even at $600


def probe_expiries(ticker: str, day: date, t: datetime, spot: float,
                   sess: dict[date, time]) -> list[date]:
    """Expiries 0–45 DTE that really trade: an ATM contract printed since the
    previous session's open. Cached per ticker/day."""
    key = CACHE / "v2exp" / f"{ticker}_{day}.json"
    if key.exists():
        return [date.fromisoformat(x) for x in json.loads(key.read_text())]
    days = [d for d in sorted(sess) if day <= d <= day + timedelta(days=MAX_DTE)]
    ks = set()
    for st in _steps_for(spot):
        ks |= {int(spot / st) * st, (int(spot / st) + 1) * st}
    syms = [build_occ_symbol(ticker, d, "call", round(k, 2)) for d in days for k in ks]
    prev = max((d for d in sess if d < day), default=day)
    got = opt_bars(syms, datetime.combine(prev, time(9, 30), ET).astimezone(UTC), t)
    exps = sorted({ac.parse_occ_symbol(s)[1] for s, v in got.items() if v})
    _write(key, json.dumps([e.isoformat() for e in exps]))
    return exps


def strike_candidates(spot: float, n: int) -> list[float]:
    """The n listed-looking strikes nearest spot (union of the usual increments)."""
    ks = set()
    for st in _steps_for(spot):
        k = int(spot * 0.85 / st) * st
        while k <= spot * 1.15:
            if k > 0:
                ks.add(round(k, 2))
            k += st
    return sorted(sorted(ks, key=lambda k: abs(k - spot))[:n])


def _spot_at(ctx_bars, ts: datetime) -> float | None:
    """Close of the 5-min bar containing ts (bars are (start, close))."""
    best = None
    for start, close in ctx_bars:
        if start <= ts:
            best = close
        else:
            break
    return best


def build_menu_chain(ticker: str, day: date, t: datetime, spot: float, sess, done5,
                     table: dict) -> tuple[list[OptionQuote], dict]:
    exps = probe_expiries(ticker, day, t, spot, sess)[:MENU_EXPIRIES]
    key = CACHE / "v2menu" / f"{ticker}_{day}_{to_et(t):%H%M}.json"
    if key.exists():
        prints = json.loads(key.read_text())
    else:
        ks = strike_candidates(spot, CANDIDATES)
        syms = [build_occ_symbol(ticker, e, r, k) for e in exps for r in ("call", "put")
                for k in ks]
        win = opt_bars(syms, t - PRINT_WINDOW, t)
        prints = {}
        for s, series in win.items():
            last = None
            for ts, px, _v in series:
                bt = datetime.fromisoformat(ts)
                if bt + timedelta(minutes=1) <= t:
                    last = (ts, px)
            if last:
                prints[s] = last
        _write(key, json.dumps(prints))

    bars = [(b.timestamp, float(b.close)) for b in done5]
    chain = []
    for s, (ts, px) in prints.items():
        bt = datetime.fromisoformat(ts)
        if t - bt > MAX_PRINT_AGE:
            continue
        _u, exp, right, k = ac.parse_occ_symbol(s)
        then = _spot_at(bars, bt) or spot
        yrs = max((datetime.combine(exp, time(16), ET) - t).total_seconds(), 1800) / (365 * 86400)
        r = delta_from_market_mid(market_mid=px, S=then, K=float(k), T=yrs, option_type=right)
        if r is None:
            continue
        delta, iv = r
        now_px = max(0.01, px + delta * (spot - then))       # move to the current stock price
        sp = research.spread_for(table, ticker, (exp - day).days)
        bid = Decimal(str(round(max(0.01, now_px * (1 - sp / 2)), 2)))
        ask = Decimal(str(round(now_px * (1 + sp / 2), 2)))
        chain.append(OptionQuote(occ_symbol=s, underlying=ticker, strike=Decimal(str(k)),
                                 expiry=exp, option_type=right, bid=bid, ask=ask,
                                 mid=Decimal(str(round(now_px, 4))),
                                 delta=Decimal(str(round(delta, 4))), gamma=None, theta=None,
                                 vega=None, implied_volatility=Decimal(str(round(iv, 4)))))
    return chain, {"expiries_listed": [e.isoformat() for e in exps], "contracts": len(chain)}


# ----------------------------------------------------------------- per sample

def build_sample(ctx: Ctx, day: date, tt: time, sess, spy, qqq, table) -> dict | None:
    t = datetime.combine(day, tt, ET).astimezone(UTC)
    bars, daily, nws, done = _fakes(ctx, t)
    if not done or to_et(done[-1].timestamp).date() != day:
        return None
    spot = float(done[-1].close)
    chain, meta = build_menu_chain(ctx.ticker, day, t, spot, sess, done, table)
    market = market_ctx(spy, qqq, t)
    snap = asyncio.run(build_snapshot(ctx.ticker, now=t, chain=chain,
                                      benchmark=market.get("_spy"), bars_fetcher=bars,
                                      daily_fetcher=daily, news_fetcher=nws))
    close = datetime.combine(day, sess[day], ET)
    snap["minutes_to_close"] = int((close - to_et(t)).total_seconds() // 60)
    return {"id": f"{ctx.ticker}_{day}_{tt:%H%M}", "ticker": ctx.ticker, "day": day.isoformat(),
            "time": f"{tt:%H:%M}", "split": research.split_of(day),
            "split_factor": ctx.factor.get(day, 1.0),
            "market": {k: v for k, v in market.items() if not k.startswith("_")},
            "menu_meta": meta, "raw": snap}


# ----------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="tune", choices=list(research.SPLITS))
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    tickers = a.tickers.split(",") if a.tickers else equities_tickers()
    lo, hi = research.SPLITS[a.split]
    today = to_et(datetime.now(UTC)).date()
    hi = min(hi, today - timedelta(days=1))
    sess = sessions(date(2024, 1, 1), today + timedelta(days=60))
    table = research.spread_table()
    print("spreads (ticker → DTE bucket):",
          {t: {b: f"{v:.1%}" for b, v in d.items()} for t, d in table.items()} or "none → 5%")

    spy = Ctx("SPY", lo, hi + HORIZON)
    qqq = Ctx("QQQ", lo, hi + HORIZON)
    days = [d for d in sorted(sess) if lo <= d <= hi]
    out_path = OUT / f"samples_{a.split}.jsonl"
    OUT.mkdir(parents=True, exist_ok=True)
    done_ids = {json.loads(x)["id"] for x in out_path.open()} if out_path.exists() else set()
    t0, n_new = _time.time(), 0
    with out_path.open("a") as out:
        for tk in tickers:
            ctx = Ctx(tk, lo, hi + HORIZON)
            jobs = [(d, tt) for d in days for tt in DECISION_TIMES
                    if f"{tk}_{d}_{tt:%H%M}" not in done_ids
                    and datetime.combine(d, tt)
                    < datetime.combine(d, sess[d]) - timedelta(minutes=15)]

            def run(job, ctx=ctx):
                try:
                    return build_sample(ctx, job[0], job[1], sess, spy, qqq, table)
                except Exception as e:  # noqa: BLE001
                    print(f"  {ctx.ticker} {job}: {type(e).__name__}: {e}", flush=True)
                    return None

            with ThreadPoolExecutor(a.workers) as ex:
                for s in ex.map(run, jobs):
                    if s:
                        out.write(json.dumps(s, default=str) + "\n")
                        n_new += 1
            out.flush()
            print(f"{tk}: {len(jobs)} jobs ({_time.time() - t0:.0f}s)", flush=True)
    print(f"wrote {n_new} samples → {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
