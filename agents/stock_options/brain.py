"""The model's part — it decides EVERYTHING about a trade: whether, call or put,
expiry (0DTE allowed), strike, quantity, limit price, and its own exit plan (stop,
take profit, time exit, review cadence). On review it can hold, sell all or part,
or rewrite its plan. Pure prompt/parse logic; the LLM call is injected.

Validation here is MECHANICAL only — "can this order exist?" (contract on the menu,
whole contracts, affordable within the pool). It never second-guesses judgment.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date

from integrations.alpaca_client import build_occ_symbol

ENTRY_SYSTEM = """You are an autonomous quantitative options trader with full, sole discretion over
a dedicated trading account. No one reviews or overrides your calls. You are judged
on one thing only: the account's profit and loss after costs.

You trade by BUYING calls or puts on US stocks (no selling to open). For each stock
you receive a complete snapshot. Weigh it in this order:
 1. PRICE ACTION FIRST — the candles, trend structure, key levels (opening range,
    gap, prior-day levels, swing highs/lows and how often they were tested, 52-week
    range), where price sits in today's range, and relative strength vs SPY.
    Indicators only confirm what price is doing; they never override it.
 2. Volatility and the option menu — implied vol, implied move per expiry, the
    bid/ask spread you will pay, and how fast each expiry decays.
 3. Market tape (SPY/QQQ), indicators, news.

You decide everything: whether to trade, call or put, which expiry (same-day
included), which strike, how many contracts, the limit price, and your exit plan —
how you will cut a loser, take a winner, and when you will re-assess. Size from the
account state you are given. Act like a machine: no fear, no hesitation, no hope.
If the expected value is positive, take the trade at the size you judge optimal;
if it is not, pass. Never trade just to be active, never avoid a good trade out of
caution.

Reply with ONLY one JSON object:
{"action": "BUY" | "NO_TRADE",
 "right": "call" | "put",
 "expiry": "YYYY-MM-DD",            // must be on the option menu
 "strike": <number>,                // must be on the menu for that expiry and right
 "quantity": <whole contracts>,
 "limit_price": <max premium per share you will pay>,
 "confidence": <0.0-1.0>,
 "price_action_read": "<what the chart is doing and the levels that matter>",
 "thesis": "<why this trade, what has to happen>",
 "exit_plan": {
   "stop": {"type": "option_pct" | "underlying_price" | "none", "value": <number|null>},
   "take_profit": {"type": "option_pct" | "underlying_price" | "none", "value": <number|null>},
   "time_exit": "<YYYY-MM-DD HH:MM ET or null>",
   "review_minutes": <how often to re-assess, 15-390>}}
option_pct values are % change of the option price from your fill (e.g. -35, +80).
underlying_price values are stock prices: for a call the stop is below and the target
above; for a put the reverse. Positions still open at 15:45 ET on expiry day are
sold. For NO_TRADE only "action", "price_action_read" and "thesis" are needed."""

REVIEW_SYSTEM = """You are the same autonomous options trader, re-assessing a position you opened.
You have full discretion. Weigh price action first. Decide with no fear and no hope:
hold, sell all or part, or rewrite your exit plan. Reply with ONLY one JSON object:
{"decision": "HOLD" | "SELL" | "UPDATE_PLAN",
 "quantity": <contracts to sell, for SELL; omit to sell all>,
 "limit_price": <min premium per share you accept, or null for a quick fill>,
 "exit_plan": <a full new exit_plan object, for UPDATE_PLAN>,
 "reason": "<one or two sentences>"}"""

STOP_TYPES = ("option_pct", "underlying_price", "none")


@dataclass
class EntryDecision:
    action: str = "NO_TRADE"
    right: str | None = None
    expiry: str | None = None
    strike: float | None = None
    quantity: int = 0
    limit_price: float | None = None
    confidence: float | None = None
    price_action_read: str = ""
    thesis: str = ""
    exit_plan: dict = field(default_factory=dict)
    occ_symbol: str | None = None
    rejected: str | None = None   # why a reply could not be executed
    adjusted: str | None = None   # mechanical change made (e.g. qty cut to cash)

    def to_dict(self) -> dict:
        return asdict(self)


def entry_prompt(snapshot: dict, market: dict, account: dict) -> str:
    return ("Account:\n" + json.dumps(account, default=str) +
            "\n\nMarket tape:\n" + json.dumps(market, default=str) +
            "\n\nStock snapshot:\n" + json.dumps(snapshot, default=str) +
            "\n\nYour decision. JSON only.")


def review_prompt(position: dict, snapshot: dict, account: dict) -> str:
    return ("Account:\n" + json.dumps(account, default=str) +
            "\n\nYour open position:\n" + json.dumps(position, default=str) +
            "\n\nLatest snapshot:\n" + json.dumps(snapshot, default=str) +
            "\n\nYour decision. JSON only.")


def extract_json(text: str) -> dict | None:
    """First balanced {...} object in the text (models wrap JSON in prose/fences)."""
    if not text:
        return None
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        return obj if isinstance(obj, dict) else None
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


def _num(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def normalize_plan(plan) -> dict:
    """Keep the model's plan as given, just in a predictable shape."""
    plan = plan if isinstance(plan, dict) else {}
    out = {}
    for k in ("stop", "take_profit"):
        leg = plan.get(k) if isinstance(plan.get(k), dict) else {}
        typ = str(leg.get("type", "none")).lower()
        out[k] = {"type": typ if typ in STOP_TYPES else "none", "value": _num(leg.get("value"))}
        if out[k]["value"] is None:
            out[k]["type"] = "none"
    te = plan.get("time_exit")
    out["time_exit"] = str(te) if te else None
    rm = _num(plan.get("review_minutes"))
    out["review_minutes"] = int(min(max(rm or 30, 15), 390))
    return out


def find_contract(menu: list[dict], right: str, expiry: str, strike: float):
    """→ (row [strike,bid,ask,iv,delta], expiry_row) if on the menu, else None."""
    for exp in menu:
        if exp.get("expiry") != expiry:
            continue
        for row in exp.get(f"{right}s", []):
            if row[0] is not None and abs(float(row[0]) - strike) < 1e-6:
                return row, exp
    return None


def parse_entry(text: str, *, menu: list[dict], cash: float, ticker: str) -> EntryDecision:
    obj = extract_json(text)
    if obj is None:
        return EntryDecision(rejected="no JSON in model reply")
    action = str(obj.get("action", "")).upper().strip()
    d = EntryDecision(
        action=action if action in ("BUY", "NO_TRADE") else "NO_TRADE",
        price_action_read=str(obj.get("price_action_read", ""))[:1000],
        thesis=str(obj.get("thesis", ""))[:1000],
        confidence=_num(obj.get("confidence")),
    )
    if action not in ("BUY", "NO_TRADE"):
        d.rejected = f"unknown action {action!r}"
        return d
    if action == "NO_TRADE":
        return d

    d.right = str(obj.get("right", "")).lower()
    d.expiry = str(obj.get("expiry", ""))
    d.strike = _num(obj.get("strike"))
    d.limit_price = _num(obj.get("limit_price"))
    d.exit_plan = normalize_plan(obj.get("exit_plan"))
    try:
        d.quantity = int(float(obj.get("quantity", 0)))
    except (TypeError, ValueError):
        d.quantity = 0
    if d.right not in ("call", "put") or d.strike is None:
        return _reject(d, "missing right/strike")
    hit = find_contract(menu, d.right, d.expiry, d.strike)
    if hit is None:
        return _reject(d, f"{d.expiry} {d.right} {d.strike} is not on the option menu")
    row, _exp = hit
    bid, ask = row[1], row[2]
    if not ask or ask <= 0:
        return _reject(d, "contract has no ask")
    if d.quantity < 1:
        return _reject(d, "quantity < 1")
    if d.limit_price is None or d.limit_price <= 0:
        d.limit_price = round((bid + ask) / 2, 2) if bid else ask
    d.limit_price = round(d.limit_price, 2)
    afford = int(cash // (d.limit_price * 100))
    if afford < 1:
        return _reject(d, f"1 contract at ${d.limit_price} exceeds available cash ${cash:,.0f}")
    if d.quantity > afford:
        d.adjusted = f"quantity {d.quantity} → {afford} (available cash ${cash:,.0f})"
        d.quantity = afford
    d.occ_symbol = build_occ_symbol(ticker, date.fromisoformat(d.expiry), d.right, d.strike)
    return d


def _reject(d: EntryDecision, why: str) -> EntryDecision:
    d.rejected = why
    d.action = "NO_TRADE"
    return d


@dataclass
class ReviewDecision:
    decision: str = "HOLD"
    quantity: int | None = None
    limit_price: float | None = None
    exit_plan: dict | None = None
    reason: str = ""


def parse_review(text: str) -> ReviewDecision:
    """Anything unparseable is HOLD (the standing exit plan still applies)."""
    obj = extract_json(text) or {}
    dec = str(obj.get("decision", "HOLD")).upper().strip()
    if dec == "EXIT":
        dec = "SELL"
    if dec not in ("HOLD", "SELL", "UPDATE_PLAN"):
        dec = "HOLD"
    r = ReviewDecision(decision=dec, reason=str(obj.get("reason", ""))[:500],
                       limit_price=_num(obj.get("limit_price")))
    q = _num(obj.get("quantity"))
    r.quantity = int(q) if q and q >= 1 else None
    if dec == "UPDATE_PLAN":
        r.exit_plan = normalize_plan(obj.get("exit_plan"))
    return r
