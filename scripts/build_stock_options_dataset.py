"""PHASE 0 — historical dataset for the stock-options engine (and its backtest).

For every watchlist stock × trading day since Feb 2024 (start of Alpaca's option
history) × decision time (10:30, 13:30 ET), rebuild the EXACT snapshot the live
engine sends the model — using only data that existed at that moment — and label
it with what a call and a put would actually have done under the engine's rules:

  * contract: earliest Friday expiry 7–21 days out, |Δ| closest to 0.45 within
    ±0.10 (Δ solved from the real option trade price at the decision time),
    price ≥ $0.30, printed in the last 15 min.
  * walk forward on REAL 1-minute option bars, checked every 5 min like the live
    sweep: stop −40%, take profit +60%, else exit at the open of the first day
    ≤ 2 days before expiry.
  * costs: Alpaca has no historical bid/ask, so each side pays half the spread
    measured live by the quote recorder (data/option_quotes/), per ticker.

Snapshots come in two forms: `raw` (as the live engine sees it) and `anon`
(ticker hidden, date removed, prices rescaled to 100, news dropped) — the model
may remember 2024–26 market history, so evaluation/training must use `anon`.

Stock data: full consolidated SIP feed (paid plan). No lookahead: 5-min bars only
once complete, daily bars before the day, news before the decision time.

Usage:
  .venv/bin/python -m scripts.build_stock_options_dataset [--tickers NVDA,MSFT]
        [--start 2024-02-01] [--end 2026-12-18] [--workers 8]
Output: data/datasets/stock_options_v1/samples.jsonl (+ a summary on stdout).
Cache:  data/backtest_cache/stockopt/ (resumable).
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import json
import pickle
import statistics
import time as _time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.requests import NewsRequest, OptionBarsRequest, StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

import integrations.alpaca_client as ac
from agents.equities.scanner import equities_tickers
from agents.stock_options import quote_log
from agents.stock_options.snapshot import build_snapshot
from integrations.alpaca_client import OptionQuote, build_occ_symbol
from trademaster.options_math import delta_from_market_mid
from trademaster.timeutils import ET, to_et

CACHE = Path("data/backtest_cache/stockopt")
OUT = Path("data/datasets/stock_options_v1")
DECISION_TIMES = (time(10, 30), time(13, 30))
MIN_DTE, MAX_DTE, TARGET_D, BAND = 7, 21, 0.45, 0.10
STOP, TAKE, EXIT_DTE, MIN_PX = 0.40, 0.60, 2, 0.30
DEFAULT_SPREAD = 0.05

# ----------------------------------------------------------------- fetch helpers


def _retry(fn, *a, **k):
    for i in range(6):
        try:
            return fn(*a, **k)
        except Exception as e:  # noqa: BLE001 — 429s and transient errors
            if i == 5:
                raise
            _time.sleep(2 + 3 * i if "429" in str(e) else 1 + i)


def stock_bars(sym: str, tf: TimeFrame, start: date, end: date, tag: str, adj: str = "split"):
    f = CACHE / f"stock_{sym}_{tag}_{adj}_{start}_{end}.pkl"   # range in the key
    if f.exists():
        return pickle.loads(f.read_bytes())
    r = _retry(ac._stock_client().get_stock_bars, StockBarsRequest(
        symbol_or_symbols=sym, timeframe=tf, feed=DataFeed.SIP, adjustment=Adjustment(adj),
        start=datetime.combine(start, time(0), UTC), end=datetime.combine(end, time(23), UTC)))
    bars = [ac._to_bar(b) for b in r.data.get(sym, [])]
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(pickle.dumps(bars))
    return bars


def news(sym: str, start: date, end: date):
    f = CACHE / f"news_{sym}.pkl"
    if f.exists():
        return pickle.loads(f.read_bytes())
    out, cur = [], datetime.combine(start, time(0), UTC)
    stop = datetime.combine(end, time(23), UTC)
    while cur < stop:  # month by month keeps each response small
        nxt = min(cur + timedelta(days=31), stop)
        token = None
        while True:
            r = _retry(ac._client().get_news, NewsRequest(
                symbols=sym, start=cur, end=nxt, limit=50, page_token=token))
            items = ac._unwrap_news(r)
            out += [SimpleNamespace(created_at=a.created_at, headline=a.headline)
                    for a in items if hasattr(a, "headline")]
            token = getattr(r, "next_page_token", None)
            if not token:
                break
        cur = nxt
    out.sort(key=lambda a: a.created_at)
    f.write_bytes(pickle.dumps(out))
    return out


def opt_bars(symbols: list[str], start: datetime, end: datetime) -> dict:
    out = {}
    for i in range(0, len(symbols), 100):
        r = _retry(ac._options_client().get_option_bars, OptionBarsRequest(
            symbol_or_symbols=symbols[i:i + 100],
            timeframe=TimeFrame(1, TimeFrameUnit.Minute), start=start, end=end))
        for s, v in r.data.items():
            out[s] = [(b.timestamp.isoformat(), float(b.close), float(b.volume)) for b in v]
    return out


# ----------------------------------------------------------------- pure logic


def spread_by_ticker(root: Path = quote_log.ROOT) -> dict[str, float]:
    """Median (ask−bid)/mid per ticker for 7–21 DTE near-the-money contracts,
    from every day the quote recorder has saved."""
    acc = defaultdict(list)
    for p in sorted(root.glob("*.jsonl.gz")):
        day = date.fromisoformat(p.name[:10])
        for rec in quote_log.read_day(p.name[:10], root):
            spot = rec["spot"]
            for occ, bid, ask, _iv, _d in rec["q"]:
                try:
                    _u, exp, _r, k = ac.parse_occ_symbol(occ)
                except ValueError:
                    continue
                if not (MIN_DTE <= (exp - day).days <= MAX_DTE) or abs(float(k) / spot - 1) > 0.04:
                    continue
                if bid and ask and bid > 0 and ask > bid:
                    mid = (bid + ask) / 2
                    if mid >= MIN_PX:
                        acc[rec["ticker"]].append((ask - bid) / mid)
    return {t: statistics.median(v) for t, v in acc.items() if len(v) >= 20}


def strike_grid(spot: float) -> list[float]:
    if spot < 60:
        steps = [0.5, 1.0]
    elif spot < 250:
        steps = [1.0, 2.5]
    elif spot < 600:
        steps = [2.5, 5.0]
    else:
        steps = [5.0, 10.0]
    ks = set()
    for st in steps:
        k = (int(spot * 0.93 / st) + 1) * st
        while k <= spot * 1.07:
            ks.add(round(k, 2))
            k += st
    return sorted(ks)


def friday_expiries(day: date, trading_days: set[date]) -> list[date]:
    out = []
    for n in range(MIN_DTE, MAX_DTE + 1):
        d = day + timedelta(days=n)
        if d.weekday() == 4:
            while d not in trading_days and d > day:   # holiday Friday → Thursday
                d -= timedelta(days=1)
            out.append(d)
    return out


def last_print(series, t: datetime, max_age_min: int = 15):
    """Last 1-min bar fully completed by t (bar ts + 1 min ≤ t) and ≤ max_age old."""
    best = None
    for ts, px, _v in series:
        bt = datetime.fromisoformat(ts)
        if bt + timedelta(minutes=1) <= t:
            best = (bt, px)
        else:
            break
    if best and (t - best[0]) <= timedelta(minutes=max_age_min + 1):
        return best[1]
    return None


def pick(cands: list[tuple], right: str, t: datetime, spot: float):
    """cands: (occ, expiry, strike, price). → (occ, expiry, strike, price, delta, iv)"""
    ok = []
    for occ, exp, k, px in cands:
        if px < MIN_PX:
            continue
        yrs = (datetime.combine(exp, time(16), ET) - t).total_seconds() / (365 * 86400)
        r = delta_from_market_mid(market_mid=px, S=spot, K=k, T=yrs, option_type=right)
        if r is None:
            continue
        d, iv = r
        if abs(abs(d) - TARGET_D) <= BAND:
            ok.append((occ, exp, k, px, d, iv))
    if not ok:
        return None
    first = min(o[1] for o in ok)
    return min((o for o in ok if o[1] == first), key=lambda o: abs(abs(o[4]) - TARGET_D))


def simulate(path, t: datetime, entry_px: float, exit_day: date, spread: float):
    """Walk 1-min closes, checked every 5 min. → dict(pnl_pct, exit, minutes)."""
    entry = entry_px * (1 + spread / 2)
    last = entry_px
    for ts, px, _v in path:
        bt = datetime.fromisoformat(ts) + timedelta(minutes=1)   # bar close time
        if bt <= t:
            continue
        last = px
        et = to_et(bt)
        if et.date() >= exit_day:
            val = last * (1 - spread / 2)
            return {"pnl_pct": val / entry - 1, "exit": "time_exit",
                    "minutes": int((bt - t).total_seconds() // 60)}
        if et.minute % 5:
            continue
        val = last * (1 - spread / 2)
        chg = val / entry - 1
        if chg <= -STOP:
            return {"pnl_pct": chg, "exit": "stop", "minutes": int((bt - t).total_seconds() // 60)}
        if chg >= TAKE:
            return {"pnl_pct": chg, "exit": "take_profit",
                    "minutes": int((bt - t).total_seconds() // 60)}
    val = last * (1 - spread / 2)
    return {"pnl_pct": val / entry - 1, "exit": "data_end", "minutes": None}


PRICE_KEYS = {"price", "session_high", "session_low", "vwap", "ema20", "ema50", "atr10",
              "macd", "macd_signal", "sma20", "sma50", "sma200", "atr14_daily", "implied_move",
              "today_open", "open", "high", "low", "close", "high_20d", "low_20d",
              "high_52w", "low_52w", "level", "opening_range_15m", "opening_range_30m"}


def anonymize(snap: dict) -> dict:
    """Hide what identifies the stock and the date; keep the SHAPE the model sees.
    Every price (stock and option alike) is rescaled so the stock = 100, which keeps
    moneyness, ranges and candle shapes intact. Candle dates become relative day
    indices, option expiries become DTE only, news is dropped (it names companies)."""
    scale = 100.0 / snap["price"]

    def sc(v):
        return round(v * scale, 3) if isinstance(v, (int, float)) else v

    def walk(d):
        out = {}
        for k, v in d.items():
            if isinstance(v, dict):
                out[k] = walk(v)
            elif isinstance(v, list) and v and isinstance(v[0], dict):
                out[k] = [walk(x) for x in v]
            elif k in PRICE_KEYS and isinstance(v, list):
                out[k] = [sc(x) for x in v]
            elif k in PRICE_KEYS:
                out[k] = sc(v)
            else:
                out[k] = v
        return out

    a = walk({k: v for k, v in snap.items()
              if k not in ("news_24h", "ticker", "time_et", "option_menu", "price_action")})
    pa = snap.get("price_action") or {}
    a["price_action"] = walk({k: v for k, v in pa.items()
                              if k not in ("candles_5m", "candles_daily")})
    a["price_action"]["candles_5m"] = [[c[0], *[sc(x) for x in c[1:5]], c[5]]
                                       for c in pa.get("candles_5m", [])]
    n = len(pa.get("candles_daily", []))
    a["price_action"]["candles_daily"] = [[f"D-{n - i}", *[sc(x) for x in c[1:5]], c[5]]
                                          for i, c in enumerate(pa.get("candles_daily", []))]
    a["option_menu"] = [{**{k: v for k, v in e.items() if k not in ("expiry", "calls", "puts")},
                         "implied_move": sc(e.get("implied_move")),
                         **{side: [[sc(r[0]), sc(r[1]), sc(r[2]), r[3], r[4]]
                                   for r in e.get(side, [])] for side in ("calls", "puts")}}
                        for e in snap.get("option_menu", [])]
    a["ticker"] = "STOCK"
    t = datetime.strptime(snap["time_et"], "%Y-%m-%d %H:%M")
    a["time_et"] = f"{t:%a %H:%M}"
    return a


# ----------------------------------------------------------------- per sample


class Ctx:
    """Split-ADJUSTED bars (continuous indicators across splits), rescaled per
    decision to that day's RAW share basis — the basis option strikes trade in.
    The factor (a known split ratio) is the only same-day value used: no lookahead."""

    def __init__(self, ticker, start, end):
        self.ticker = ticker
        # a year of dailies before the first sample (52w levels, SMA200)
        warm = start - timedelta(days=400)
        five = TimeFrame(5, TimeFrameUnit.Minute)
        self.m5 = [b for b in stock_bars(ticker, five, warm, end, "5m")
                   if time(9, 30) <= to_et(b.timestamp).time() < time(16, 0)]
        self.m5_end = [b.timestamp + timedelta(minutes=5) for b in self.m5]
        self.daily = stock_bars(ticker, TimeFrame(1, TimeFrameUnit.Day), warm, end, "1d")
        self.daily_day = [to_et(b.timestamp).date() for b in self.daily]
        raw = stock_bars(ticker, TimeFrame(1, TimeFrameUnit.Day), warm, end, "1d", adj="raw")
        adj = dict(zip(self.daily_day, (float(b.close) for b in self.daily), strict=True))
        self.factor = {to_et(b.timestamp).date(): float(b.close) / adj[to_et(b.timestamp).date()]
                       for b in raw if to_et(b.timestamp).date() in adj}
        self.news = news(ticker, start - timedelta(days=2), end)
        self.news_t = [a.created_at for a in self.news]

    def done_5m(self, t: datetime, n: int):
        i = bisect.bisect_right(self.m5_end, t)
        return self.m5[max(0, i - n):i]

    def daily_before(self, day: date, n: int):
        i = bisect.bisect_left(self.daily_day, day)
        return self.daily[max(0, i - n):i]


def _scale(bars, f: float):
    if abs(f - 1) < 1e-6:
        return list(bars)
    m = Decimal(str(f))
    return [ac.Bar(timestamp=b.timestamp, open=b.open * m, high=b.high * m,
                   low=b.low * m, close=b.close * m,
                   volume=int(b.volume / f), vwap=(b.vwap * m) if b.vwap else None)
            for b in bars]


def _fakes(ctx: Ctx, t: datetime):
    day = to_et(t).date()
    f = ctx.factor.get(day, 1.0)
    done = _scale(ctx.done_5m(t, 78), f)
    prior = _scale(ctx.daily_before(day, 260), f)

    async def bars(_s, timeframe_minutes=5, limit=78, warmup_days=1):
        return done[-limit:]

    async def daily(_s, limit=260):
        return prior[-limit:]

    async def nws(_syms, hours_back=24, limit=5):
        lo, hi = bisect.bisect_left(ctx.news_t, t - timedelta(hours=hours_back)), \
            bisect.bisect_left(ctx.news_t, t)
        return list(reversed(ctx.news[lo:hi]))[:limit]

    return bars, daily, nws, done


def market_ctx(spy: Ctx, qqq: Ctx, t: datetime) -> dict:
    """Same keys as the live market_context(), incl. the `_spy` benchmark."""
    out: dict = {}
    for name, c in (("SPY", spy), ("QQQ", qqq)):
        done = c.done_5m(t, 1)
        prev = c.daily_before(to_et(t).date(), 30)
        if not (done and prev):
            continue
        px = float(done[-1].close)
        out[f"{name}_day_change_pct"] = round((px / float(prev[-1].close) - 1) * 100, 2)
        for n in (5, 20):
            if len(prev) >= n:
                out[f"{name}_{n}d_change_pct"] = round((px / float(prev[-n].close) - 1) * 100, 2)
        if name == "SPY":
            out["_spy"] = {"price": px, "closes": [float(b.close) for b in prev],
                           "day_change_pct": out["SPY_day_change_pct"]}
    return out


def build_sample(ctx: Ctx, day: date, tt: time, trading_days: set[date], spy, qqq,
                 spread: float) -> dict | None:
    t = datetime.combine(day, tt, ET).astimezone(UTC)
    key = CACHE / "opt" / f"{ctx.ticker}_{day}_{tt:%H%M}.json"
    bars, daily, nws, done = _fakes(ctx, t)
    if not done or to_et(done[-1].timestamp).date() != day:
        return None
    spot = float(done[-1].close)

    if key.exists():
        cached = json.loads(key.read_text())
    else:
        exps = friday_expiries(day, trading_days)[:2]
        syms = [build_occ_symbol(ctx.ticker, e, r, k) for e in exps for r in ("call", "put")
                for k in strike_grid(spot)]
        win = opt_bars(syms, t - timedelta(minutes=30), t)
        cands = {"call": [], "put": []}
        for s, series in win.items():
            px = last_print(series, t)
            if px is None or sum(v for _ts, _p, v in series) < 5:
                continue
            _u, exp, right, k = ac.parse_occ_symbol(s)
            cands["call" if right == "call" else "put"].append((s, exp.isoformat(), float(k), px))
        cached = {"spot": spot, "cands": cands, "paths": {}}
        for right in ("call", "put"):
            p = pick([(o, date.fromisoformat(e), k, px) for o, e, k, px in cands[right]],
                     right, t, spot)
            if p is None:
                continue
            exp = p[1]
            later = [d for d in trading_days if d >= exp - timedelta(days=EXIT_DTE)]
            exit_day = min(later) if later else exp
            if exit_day <= day:   # calendar doesn't reach the exit → no usable label
                continue
            fwd = opt_bars([p[0]], t - timedelta(minutes=1),
                           datetime.combine(exit_day, time(10, 0), ET).astimezone(UTC))
            cached["paths"][right] = {"pick": [p[0], p[1].isoformat(), p[2], p[3], p[4], p[5]],
                                      "exit_day": exit_day.isoformat(), "path": fwd.get(p[0], [])}
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text(json.dumps(cached))

    # ATM IV + implied move for the snapshot, from the candidates' solved IVs
    chain = []
    for right in ("call", "put"):
        for o, e, k, px in cached["cands"][right]:
            exp = date.fromisoformat(e)
            yrs = (datetime.combine(exp, time(16), ET) - t).total_seconds() / (365 * 86400)
            r = delta_from_market_mid(market_mid=px, S=spot, K=k, T=yrs, option_type=right)
            if r:
                # no historical quotes: bid/ask = last trade ± the measured half-spread
                bid = Decimal(str(round(px * (1 - spread / 2), 2)))
                ask = Decimal(str(round(px * (1 + spread / 2), 2)))
                strike = Decimal(str(k))
                chain.append(OptionQuote(occ_symbol=o, underlying=ctx.ticker, strike=strike,
                                         expiry=exp, option_type=right, bid=bid,
                                         ask=ask, mid=Decimal(str(px)), delta=Decimal(str(r[0])),
                                         gamma=None, theta=None, vega=None,
                                         implied_volatility=Decimal(str(r[1]))))
    market = market_ctx(spy, qqq, t)
    snap = asyncio.run(build_snapshot(ctx.ticker, now=t, chain=chain, benchmark=market.get("_spy"),
                                      bars_fetcher=bars, daily_fetcher=daily, news_fetcher=nws))
    snap["minutes_to_close"] = int(
        (datetime.combine(day, time(16), ET) - to_et(t)).total_seconds() // 60)
    labels = {}
    for right, info in cached["paths"].items():
        occ, exp, k, px, d, iv = info["pick"]
        res = simulate(info["path"], t, px, date.fromisoformat(info["exit_day"]), spread)
        labels[right] = {"occ": occ, "expiry": exp, "strike": k, "price": px,
                         "delta": round(d, 3), "iv": round(iv, 4), **res,
                         # data_end = the contract stopped printing before the exit day
                         # (renamed at a split, or never traded again) → unusable label
                         "valid": res["exit"] != "data_end",
                         "pnl_usd_1ct": round(res["pnl_pct"] * px * (1 + spread / 2) * 100, 2)}
    return {"id": f"{ctx.ticker}_{day}_{tt:%H%M}", "ticker": ctx.ticker, "day": day.isoformat(),
            "time": f"{tt:%H:%M}", "spread_assumed": round(spread, 4),
            "market": {k: v for k, v in market.items() if not k.startswith("_")},
            "menu_quotes": "synthetic: last trade ± measured half-spread (no historical quotes)",
            "raw": snap, "anon": anonymize(snap),
            "labels": labels}


# ----------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--start", default="2024-02-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    tickers = a.tickers.split(",") if a.tickers else equities_tickers()
    start = date.fromisoformat(a.start)
    # labels need the forward window: stop ~4 weeks before today
    default_end = to_et(datetime.now(UTC)).date() - timedelta(days=28)
    end = date.fromisoformat(a.end) if a.end else default_end

    spreads = spread_by_ticker()
    print("spread assumed per ticker (from the live quote recorder):",
          {k: f"{v:.1%}" for k, v in spreads.items()} or "none yet → 5%")
    bench_end = end + timedelta(days=30)
    spy, qqq = Ctx("SPY", start, bench_end), Ctx("QQQ", start, bench_end)
    trading_days = {to_et(b.timestamp).date() for b in spy.daily}

    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / "samples.jsonl"
    done_ids = set()
    if out_path.exists():
        done_ids = {json.loads(line)["id"] for line in out_path.open()}
    t0 = _time.time()
    n_new = 0
    with out_path.open("a") as out:
        for tk in tickers:
            ctx = Ctx(tk, start, end + timedelta(days=30))
            jobs = [(d, tt) for d in sorted(trading_days) if start <= d <= end
                    for tt in DECISION_TIMES if f"{tk}_{d}_{tt:%H%M}" not in done_ids]
            sp = spreads.get(tk, DEFAULT_SPREAD)

            def run(job, ctx=ctx, sp=sp):
                try:
                    return build_sample(ctx, job[0], job[1], trading_days, spy, qqq, sp)
                except Exception as e:  # noqa: BLE001
                    print(f"  {ctx.ticker} {job}: {type(e).__name__}: {e}")
                    return None

            with ThreadPoolExecutor(a.workers) as ex:
                for s in ex.map(run, jobs):
                    if s:
                        out.write(json.dumps(s, default=str) + "\n")
                        n_new += 1
            out.flush()
            print(f"{tk}: {len(jobs)} jobs  ({_time.time() - t0:.0f}s elapsed)", flush=True)
    print(f"wrote {n_new} new samples → {out_path}")
    summarize(out_path)
    return 0


def summarize(path: Path) -> None:
    rows = [json.loads(line) for line in path.open()]
    print(f"\n{len(rows)} samples")
    for right in ("call", "put"):
        xs = [r["labels"][right] for r in rows
              if right in r["labels"] and r["labels"][right].get("valid", True)]
        if not xs:
            continue
        p = [x["pnl_pct"] for x in xs]
        ex = defaultdict(int)
        for x in xs:
            ex[x["exit"]] += 1
        print(f"  ALWAYS {right.upper():4}: n={len(p)} win {sum(v > 0 for v in p) / len(p):.0%} "
              f"avg {statistics.mean(p):+.1%} median {statistics.median(p):+.1%}  exits {dict(ex)}")
    by = defaultdict(lambda: defaultdict(list))
    for r in rows:
        for right, x in r["labels"].items():
            if x.get("valid", True):
                by[r["ticker"]][right].append(x["pnl_pct"])
    for tk, d in sorted(by.items()):
        print(f"  {tk:5} " + "  ".join(f"{k} n={len(v)} avg {statistics.mean(v):+.1%}"
                                         for k, v in d.items()))


if __name__ == "__main__":
    raise SystemExit(main())
