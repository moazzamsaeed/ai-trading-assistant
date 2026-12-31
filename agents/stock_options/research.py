"""Research plumbing for evaluating / training the stock-options model on history.

* SPLITS — fixed walk-forward periods. TEST is sealed: tools refuse it unless
  explicitly asked for the one final run.
* anonymize() — the model may remember 2024–26 markets, so history is shown with
  the ticker hidden, every price scaled so the stock = 100 (the account is scaled
  by the same factor, so position sizing means the same thing), and every date
  shifted forward exactly 365 weeks (weekday and season kept, year in the 2030s).
  The model answers in that world; map_back() turns its answer into the real
  contract, real prices and real dates.
* spread_table() — bid/ask spread per ticker and DTE bucket, from the live quote
  recorder (Alpaca has no historical option quotes).
"""
from __future__ import annotations

import copy
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import integrations.alpaca_client as ac
from agents.stock_options import quote_log
from agents.stock_options.brain import EntryDecision

SPLITS = {
    "train": (date(2024, 2, 1), date(2026, 3, 31)),
    "tune": (date(2026, 4, 15), date(2026, 7, 31)),    # 2-week gaps stop labels leaking
    "test": (date(2026, 8, 15), date(2099, 12, 31)),   # SEALED — one final run only
}


def split_of(day: date) -> str | None:
    for name, (lo, hi) in SPLITS.items():
        if lo <= day <= hi:
            return name
    return None


# ----------------------------------------------------------------- anonymize

DATE_SHIFT = timedelta(weeks=365)        # 2,555 days: same weekday, ~same calendar day
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

PRICE_KEYS = {"price", "session_high", "session_low", "vwap", "ema20", "ema50", "atr10",
              "macd", "macd_signal", "sma20", "sma50", "sma200", "atr14_daily",
              "implied_move", "today_open", "open", "high", "low", "close", "high_20d",
              "low_20d", "high_52w", "low_52w", "level", "opening_range_15m",
              "opening_range_30m", "spot"}


def shift_date_str(s: str, delta: timedelta) -> str:
    m = _DATE_RE.match(s)
    if not m:
        return s
    d = date.fromisoformat(m.group(1)) + delta
    return d.isoformat() + s[10:]


def _shift_any(v, delta):
    return shift_date_str(v, delta) if isinstance(v, str) else v


def anonymize(snap: dict, account: dict) -> tuple[dict, dict, float]:
    """→ (anon snapshot, anon account, scale). Pure; the raw snapshot is untouched."""
    scale = 100.0 / snap["price"]

    def sc(v):
        return round(v * scale, 3) if isinstance(v, (int, float)) and \
            not isinstance(v, bool) else v

    def walk(d):
        if isinstance(d, list):
            return [walk(x) for x in d]
        if not isinstance(d, dict):
            return _shift_any(d, DATE_SHIFT)
        out = {}
        for k, v in d.items():
            if k in PRICE_KEYS and isinstance(v, list) and v and not isinstance(v[0], dict):
                out[k] = [sc(x) for x in v]
            elif k in PRICE_KEYS and not isinstance(v, (dict, list)):
                out[k] = sc(v)
            else:
                out[k] = walk(v)
        return out

    body = {k: v for k, v in snap.items()
            if k not in ("news_24h", "ticker", "option_menu", "price_action")}
    a = walk(body)
    pa = copy.deepcopy(snap.get("price_action") or {})
    c5 = pa.pop("candles_5m", [])
    cd = pa.pop("candles_daily", [])
    a["price_action"] = walk(pa)
    a["price_action"]["candles_5m"] = [[c[0], *[sc(x) for x in c[1:5]], c[5]] for c in c5]
    a["price_action"]["candles_daily"] = [
        [shift_date_str(c[0], DATE_SHIFT), *[sc(x) for x in c[1:5]], c[5]] for c in cd]
    a["option_menu"] = [
        {**{k: v for k, v in e.items() if k not in ("expiry", "calls", "puts", "implied_move")},
         "expiry": shift_date_str(e["expiry"], DATE_SHIFT),
         "implied_move": sc(e.get("implied_move")),
         **{side: [[sc(r[0]), sc(r[1]), sc(r[2]), r[3], r[4]] for r in e.get(side, [])]
            for side in ("calls", "puts")}}
        for e in snap.get("option_menu", [])]
    a["ticker"] = "STOCK"
    a["news_24h"] = []
    acct = {k: (round(v * scale, 2) if k.endswith("_usd") else v) for k, v in account.items()}
    return a, acct, scale


def map_back(d: EntryDecision, *, raw_menu: list[dict], anon_menu: list[dict],
             scale: float, ticker: str) -> dict | None:
    """The model's BUY in anon terms → the real contract and real plan. None if the
    contract can't be located (parse_entry already checked it is on the anon menu)."""
    for ei, e in enumerate(anon_menu):
        if e["expiry"] != d.expiry:
            continue
        rows = e.get(f"{d.right}s", [])
        for ri, r in enumerate(rows):
            if r[0] is not None and abs(float(r[0]) - float(d.strike)) < 1e-6:
                raw_e = raw_menu[ei]
                raw_r = raw_e[f"{d.right}s"][ri]
                exp = date.fromisoformat(raw_e["expiry"])
                plan = copy.deepcopy(d.exit_plan or {})
                for leg in ("stop", "take_profit"):
                    p = plan.get(leg) or {}
                    if p.get("type") == "underlying_price" and p.get("value") is not None:
                        p["value"] = p["value"] / scale
                if plan.get("time_exit"):
                    plan["time_exit"] = shift_date_str(plan["time_exit"], -DATE_SHIFT)
                return {
                    "occ": ac.build_occ_symbol(ticker, exp, d.right, raw_r[0]),
                    "right": d.right, "expiry": exp, "strike": float(raw_r[0]),
                    "bid": float(raw_r[1]), "ask": float(raw_r[2]),
                    "mid": (float(raw_r[1]) + float(raw_r[2])) / 2,
                    "limit": (d.limit_price / scale) if d.limit_price else None,
                    "qty": d.quantity, "plan": plan,
                }
    return None


# ----------------------------------------------------------------- spreads

DTE_BUCKETS = ((0, 1, "0-1"), (2, 6, "2-6"), (7, 21, "7-21"), (22, 999, "22+"))
MIN_OBS = 20
DEFAULT_SPREAD = 0.05


def dte_bucket(dte: int) -> str:
    for lo, hi, name in DTE_BUCKETS:
        if lo <= dte <= hi:
            return name
    return "22+"


def spread_table(root: Path = quote_log.ROOT) -> dict:
    """{ticker: {bucket: median (ask−bid)/mid, "all": …}} for near-the-money
    (±4%) contracts priced ≥ $0.30, from every day the recorder has saved."""
    acc: dict = defaultdict(lambda: defaultdict(list))
    for p in sorted(root.glob("*.jsonl.gz")):
        day = date.fromisoformat(p.name[:10])
        for rec in quote_log.read_day(p.name[:10], root):
            spot = rec["spot"]
            for occ, bid, ask, _iv, _d in rec["q"]:
                try:
                    _u, exp, _r, k = ac.parse_occ_symbol(occ)
                except ValueError:
                    continue
                if abs(float(k) / spot - 1) > 0.04 or not (bid and ask and ask > bid > 0):
                    continue
                mid = (bid + ask) / 2
                if mid < 0.30:
                    continue
                sp = (ask - bid) / mid
                acc[rec["ticker"]][dte_bucket((exp - day).days)].append(sp)
                acc[rec["ticker"]]["all"].append(sp)
    return {t: {b: statistics.median(v) for b, v in d.items() if len(v) >= MIN_OBS}
            for t, d in acc.items()}


def spread_for(table: dict, ticker: str, dte: int) -> float:
    t = table.get(ticker, {})
    return t.get(dte_bucket(dte)) or t.get("all") or DEFAULT_SPREAD


def fake_now(t: datetime) -> datetime:
    return t + DATE_SHIFT
