"""Market snapshot per ticker — the exact data the model sees (also logged with
every decision so the model can be graded later on what it actually knew).

Sections, in the order the model should weigh them:
  price_action — raw candles (today's 5-min, last 20 daily), key levels (opening
                 range, gap, prior day, swing highs/lows with touch counts, 52-week
                 range), intraday structure and relative strength vs SPY
  intraday_5m / daily — indicator summaries
  option_menu — every listed expiry 0–45 DTE with bid/ask/IV/delta for the strikes
                around the money: the model picks expiry, strike and size from here
  news_24h
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta

from integrations import alpaca_client
from trademaster import indicators
from trademaster.logging import get_logger
from trademaster.timeutils import to_et

log = get_logger(__name__)

CANDLES_5M = 24
CANDLES_DAILY = 20
DAILY_LOOKBACK = 260          # one trading year: 52-week range + swing levels
MENU_EXPIRIES = 8
MENU_STRIKES_PER_SIDE = 10    # per right per expiry, nearest the money


def _r(v, n=2):
    try:
        return round(float(v), n) if v is not None else None
    except (TypeError, ValueError):
        return None


def _pct(a, b):
    return _r((float(a) / float(b) - 1) * 100, 2) if a and b else None


def daily_features(daily, price: float) -> dict:
    """Swing-scale indicator context from completed daily bars (oldest-first)."""
    if not daily:
        return {}
    closes = [float(b.close) for b in daily]
    out = {
        "sma20": _r(sum(closes[-20:]) / len(closes[-20:])) if len(closes) >= 20 else None,
        "sma50": _r(sum(closes[-50:]) / len(closes[-50:])) if len(closes) >= 50 else None,
        "sma200": _r(sum(closes[-200:]) / 200) if len(closes) >= 200 else None,
        "ret_5d_pct": _pct(price, closes[-5]) if len(closes) >= 5 else None,
        "ret_20d_pct": _pct(price, closes[-20]) if len(closes) >= 20 else None,
        "adx14_daily": _r(indicators.adx(daily[-60:], 14)),
        "rsi14_daily": _r(indicators.rsi(daily[-60:], 14)),
        "atr14_daily": _r(indicators.atr(daily[-60:], 14)),
    }
    return {k: v for k, v in out.items() if v is not None}


def swing_levels(daily, price: float, atr: float | None, *, wing: int = 3,
                 lookback: int = 120, n: int = 3) -> dict:
    """Support/resistance ZONES from daily swing pivots (a bar higher/lower than
    `wing` bars each side). Pivots within ¼ daily ATR of each other are one zone —
    `touches` = how many separate swing reversals happened there, `last_test_days_ago`
    = trading days since the most recent one. The `n` nearest zones above the price
    are resistance, below are support."""
    bars = daily[-lookback:]
    piv: list[tuple[float, int]] = []          # (price, bar index)
    for i in range(wing, len(bars) - wing):
        h, lo = float(bars[i].high), float(bars[i].low)
        if all(h >= float(bars[j].high) for j in range(i - wing, i + wing + 1)):
            piv.append((h, i))
        if all(lo <= float(bars[j].low) for j in range(i - wing, i + wing + 1)):
            piv.append((lo, i))
    tol = 0.25 * atr if atr else price * 0.005
    zones: list[list[tuple[float, int]]] = []
    for p in sorted(piv):
        if zones and p[0] - zones[-1][-1][0] <= tol:
            zones[-1].append(p)
        else:
            zones.append([p])

    def describe(z):
        level = sum(p for p, _ in z) / len(z)
        d = {"level": _r(level), "dist_pct": _pct(level, price), "touches": len(z),
             "last_test_days_ago": len(bars) - 1 - max(i for _, i in z)}
        if atr:
            d["dist_atr"] = _r((level - price) / atr, 2)
        return d

    levels = [describe(z) for z in zones]
    above = sorted((d for d in levels if float(d["level"]) > price),
                   key=lambda d: float(d["level"]))[:n]
    below = sorted((d for d in levels if float(d["level"]) <= price),
                   key=lambda d: -float(d["level"]))[:n]
    return {"resistance": above, "support": below}


def price_action(today, recent_5m, daily, price: float, *, benchmark: dict | None) -> dict:
    """Candles + levels + structure. `today` = today's completed 5-min bars."""
    out: dict = {
        "candles_5m": [[f"{to_et(b.timestamp):%H:%M}", _r(b.open), _r(b.high), _r(b.low),
                        _r(b.close), int(b.volume)] for b in recent_5m[-CANDLES_5M:]],
        "candles_daily": [[f"{to_et(b.timestamp):%Y-%m-%d}", _r(b.open), _r(b.high), _r(b.low),
                           _r(b.close), int(b.volume)] for b in daily[-CANDLES_DAILY:]],
    }
    lv: dict = {}
    if today:
        lv["today_open"] = _r(today[0].open)
        lv["session_high"] = _r(max(float(b.high) for b in today))
        lv["session_low"] = _r(min(float(b.low) for b in today))
        rng = float(lv["session_high"]) - float(lv["session_low"])
        lv["pos_in_day_range_pct"] = _r((price - float(lv["session_low"])) / rng * 100, 1) \
            if rng > 0 else None
        for n, label in ((3, "opening_range_15m"), (6, "opening_range_30m")):
            if len(today) >= n:
                lv[label] = [_r(min(float(b.low) for b in today[:n])),
                             _r(max(float(b.high) for b in today[:n]))]
    if daily:
        prev = daily[-1]
        lv["prev_day"] = {"open": _r(prev.open), "high": _r(prev.high), "low": _r(prev.low),
                          "close": _r(prev.close)}
        if today:
            lv["gap_pct"] = _pct(today[0].open, prev.close)
        lv["high_20d"] = _r(max(float(b.high) for b in daily[-20:]))
        lv["low_20d"] = _r(min(float(b.low) for b in daily[-20:]))
        yr = daily[-252:]
        lv["high_52w"] = _r(max(float(b.high) for b in yr))
        lv["low_52w"] = _r(min(float(b.low) for b in yr))
        lv["pct_from_52w_high"] = _pct(price, lv["high_52w"])
        atr = indicators.atr(daily[-60:], 14)
        lv.update(swing_levels(daily, price, float(atr) if atr else None))
    out["levels"] = lv

    last = recent_5m[-12:]
    if len(last) >= 2:
        hh = sum(1 for a, b in zip(last, last[1:], strict=False) if b.high > a.high)
        ll = sum(1 for a, b in zip(last, last[1:], strict=False) if b.low < a.low)
        out["structure_last_hour"] = {"higher_highs": hh, "lower_lows": ll,
                                      "bars": len(last) - 1}

    if benchmark and daily:
        rs = {}
        day_chg = _pct(price, daily[-1].close)
        if day_chg is not None and benchmark.get("day_change_pct") is not None:
            rs["vs_spy_today_pct"] = _r(day_chg - benchmark["day_change_pct"])
        closes = [float(b.close) for b in daily]
        bc = benchmark.get("closes") or []
        for n in (5, 20):
            if len(closes) >= n and len(bc) >= n and benchmark.get("price"):
                mine, spy = price / closes[-n], benchmark["price"] / bc[-n]
                rs[f"vs_spy_{n}d_pct"] = _r((mine - spy) * 100)
        out["relative_strength"] = rs
    return out


def option_menu(chain, price: float, now: datetime) -> list[dict]:
    """Per expiry (nearest MENU_EXPIRIES, 0–45 DTE as fetched): ATM IV, implied move,
    and [strike, bid, ask, iv, delta] for the strikes nearest the money, both rights."""
    if not chain:
        return []
    today = to_et(now).date()
    by_exp: dict[date, list] = {}
    for q in chain:
        by_exp.setdefault(q.expiry, []).append(q)
    menu = []
    for exp in sorted(by_exp)[:MENU_EXPIRIES]:
        qs = by_exp[exp]
        row: dict = {"expiry": exp.isoformat(), "dte": (exp - today).days}
        ivs = [q for q in qs if q.implied_volatility]
        if ivs:
            atm = min(ivs, key=lambda q: abs(float(q.strike) - price))
            iv = float(atm.implied_volatility)
            t = max((exp - today).days, 0.5) / 365
            row["atm_iv_pct"] = _r(iv * 100, 1)
            row["implied_move"] = _r(price * iv * math.sqrt(t))
        for right in ("call", "put"):
            side = sorted((q for q in qs if q.option_type == right),
                          key=lambda q: abs(float(q.strike) - price))[:2 * MENU_STRIKES_PER_SIDE]
            row[f"{right}s"] = [[_r(q.strike), _r(q.bid), _r(q.ask),
                                 _r(q.implied_volatility, 3), _r(q.delta, 3)]
                                for q in sorted(side, key=lambda q: q.strike)]
        menu.append(row)
    return menu


async def build_snapshot(
    ticker: str,
    *,
    now: datetime,
    chain=None,
    benchmark: dict | None = None,
    bars_fetcher=alpaca_client.get_recent_bars,
    daily_fetcher=alpaca_client.get_daily_bars,
    news_fetcher=alpaca_client.get_recent_news,
) -> dict:
    """Everything the model gets for one ticker. Fail-open per section."""
    et = to_et(now)
    session_open = et.replace(hour=9, minute=30, second=0, microsecond=0)
    bars = await bars_fetcher(ticker, timeframe_minutes=5, limit=78, warmup_days=1)
    if not bars:
        raise ValueError(f"no intraday bars for {ticker}")
    snap = indicators.snapshot(bars, session_start_et=session_open)
    price = float(bars[-1].close)
    today = [b for b in bars if to_et(b.timestamp) >= session_open]

    try:
        daily = await daily_fetcher(ticker, limit=DAILY_LOOKBACK)
        daily = [b for b in daily if to_et(b.timestamp).date() < et.date()]
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_daily_failed", ticker=ticker, error=str(e))
        daily = []

    headlines: list[str] = []
    try:
        news = await news_fetcher((ticker,), hours_back=24, limit=5)
        headlines = [f"{to_et(a.created_at):%m-%d %H:%M} {a.headline}" for a in news[:5]]
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_news_failed", ticker=ticker, error=str(e))

    out = {
        "ticker": ticker,
        "time_et": f"{et:%Y-%m-%d %H:%M}",
        "minutes_to_close": None,
        "price": _r(price),
        "price_action": price_action(today, bars, daily, price, benchmark=benchmark),
        "intraday_5m": {
            "vwap": _r(snap.get("vwap")),
            "pct_from_vwap": _pct(price, snap.get("vwap")),
            "rsi9": _r(snap.get("rsi9"), 1),
            "ema20": _r(snap.get("ema20")),
            "ema50": _r(snap.get("ema50")),
            "macd": _r(snap.get("macd"), 3),
            "macd_signal": _r(snap.get("macd_signal"), 3),
            "atr10": _r(snap.get("atr10")),
            "volume_ratio_20": _r(snap.get("volume_ratio_20")),
        },
        "daily": daily_features(daily, price),
        "option_menu": option_menu(chain, price, now) if chain else [],
        "news_24h": headlines,
    }
    if daily:
        out["day_change_pct"] = _pct(price, daily[-1].close)
    return out


async def market_context(*, now: datetime, daily_fetcher=alpaca_client.get_daily_bars,
                         quote_fetcher=alpaca_client.get_latest_stock_quote) -> dict:
    """SPY/QQQ day and 5/20-day change — the tape every single-stock idea trades
    against. Also returns SPY's closes for relative strength (key `_spy`)."""
    ctx: dict = {}
    for sym in ("SPY", "QQQ"):
        try:
            q = await quote_fetcher(sym)
            d = await daily_fetcher(sym, limit=30)
            d = [b for b in d if to_et(b.timestamp).date() < to_et(now).date()]
            if not d:
                continue
            px = float(q.mid)
            ctx[f"{sym}_day_change_pct"] = _pct(px, d[-1].close)
            for n in (5, 20):
                if len(d) >= n:
                    ctx[f"{sym}_{n}d_change_pct"] = _pct(px, d[-n].close)
            if sym == "SPY":
                ctx["_spy"] = {"price": px, "closes": [float(b.close) for b in d],
                               "day_change_pct": ctx["SPY_day_change_pct"]}
        except Exception as e:  # noqa: BLE001
            log.warning("stock_opt_ctx_failed", symbol=sym, error=str(e))
    return ctx


def dte_window(now: datetime, min_dte: int, max_dte: int) -> tuple[date, date]:
    d = to_et(now).date()
    return d + timedelta(days=min_dte), d + timedelta(days=max_dte)
