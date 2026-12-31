"""Stock-options engine — the self-hosted model is an autonomous trader; code executes.

ENTRY (every 30 min, 09:45 → close−15m): for each watchlist stock the model gets the
account state, the market tape and a full snapshot (price action, indicators, the
option menu 0–45 DTE, news) and decides everything: trade or not, call/put, expiry,
strike, quantity, limit price and its exit plan. Code only checks the order can
exist (contract on the menu, whole contracts, affordable within the pool).

EXIT (every 5 min): code watches the model's OWN plan levels (option-% or stock-
price stop/target, time exit) and runs the model's review when its chosen
`review_minutes` is due; on review the model can hold, sell all/part, or rewrite
its plan. The one fixed rule: anything open at 15:45 ET on expiry day is sold
(otherwise an ITM option is exercised into shares).

Boundaries of the experiment (not judgment limits): the pool
(STOCK_OPTIONS_CAPITAL_USD), long calls/puts only, the expiry-day close, and the
user's kill switch. If the model is unreachable nothing new opens; open positions
keep their last plan.

Every model decision (NO_TRADE and HOLD included) is appended with its full input
and reasoning to data/stock_options_decisions.jsonl.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

from sqlalchemy import select

from agents.equities.scanner import equities_tickers
from agents.options.strategist import _enrich_chain_with_bs_greeks
from agents.stock_options import STRATEGIES, STRATEGY_CALL, STRATEGY_PUT, brain, quote_log
from agents.stock_options.contracts import exit_limit
from agents.stock_options.snapshot import build_snapshot, dte_window, market_context
from integrations import alpaca_client
from trademaster import market_hours
from trademaster.config import get_settings
from trademaster.db import Trade, get_cumulative_realized_pnl, make_session_factory
from trademaster.llm import local_client
from trademaster.logging import get_logger
from trademaster.timeutils import ET, to_et

log = get_logger(__name__)

DECISIONS_LOG = Path("data/stock_options_decisions.jsonl")
ENTRY_FILL_WAIT_S = 45.0
EXIT_FILL_WAIT_S = 30.0
FIRST_ENTRY = time(9, 45)
EXPIRY_DAY_CLOSE_LEAD = timedelta(minutes=15)   # sell anything expiring today by close−15m

Poster = Callable[[str], Awaitable[None]]


async def _noop(_t: str) -> None:
    return None


async def _llm(prompt: str, *, system: str) -> tuple[str, str]:
    resp, reasoning = await local_client.complete_with_reasoning(prompt, system=system)
    return resp.text, reasoning


def _split(reply) -> tuple[str, str]:
    """llm() may return text or (text, reasoning)."""
    return reply if isinstance(reply, tuple) else (reply, "")


@dataclass
class Deps:
    """Every external touchpoint, injectable for tests."""
    llm: Callable[..., Awaitable] = _llm
    llm_ready: Callable[[], bool] = local_client.is_configured
    chain_fetcher: Callable = alpaca_client.get_options_chain
    quote_fetcher: Callable = alpaca_client.get_single_option_quote
    stock_quote: Callable = alpaca_client.get_latest_stock_quote
    # Full consolidated (SIP) bars — the paid plan; IEX alone is ~2% of volume.
    bars_fetcher: Callable = partial(alpaca_client.get_recent_bars, feed="sip")
    daily_fetcher: Callable = partial(alpaca_client.get_daily_bars, feed="sip")
    news_fetcher: Callable = alpaca_client.get_recent_news
    submit_limit: Callable = alpaca_client.submit_single_option_limit
    submit_market_sell: Callable = alpaca_client.submit_single_option_sell
    wait: Callable = alpaca_client.wait_for_order
    cancel: Callable = alpaca_client.cancel_order
    positions: Callable = alpaca_client.get_positions
    tickers: Callable[[], list[str]] = equities_tickers
    session_factory: Callable | None = None
    decisions_log: Path = field(default_factory=lambda: DECISIONS_LOG)
    record_quotes: bool = True

    def sf(self):
        return self.session_factory or make_session_factory()


# ----------------------------------------------------------------- bookkeeping

def open_trades(sf) -> list[Trade]:
    with sf() as s:
        return list(s.execute(select(Trade).where(
            Trade.strategy.in_(STRATEGIES), Trade.closed_at.is_(None))).scalars())


def pool_capital(sf) -> Decimal:
    realized = get_cumulative_realized_pnl(sf, strategies=STRATEGIES)
    return max(Decimal("0"), get_settings().stock_options_capital_usd + realized)


def realized_today(sf, now: datetime) -> Decimal:
    start = to_et(now).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    with sf() as s:
        rows = s.execute(select(Trade.realized_pnl_usd).where(
            Trade.strategy.in_(STRATEGIES), Trade.closed_at >= start)).scalars()
        return sum((Decimal(str(v)) for v in rows if v is not None), Decimal("0"))


def available_cash(sf) -> Decimal:
    """Pool value minus premium tied up in open positions (cost basis)."""
    tied = sum((Decimal(str(t.entry_price)) * 100 * Decimal(str(t.qty)) for t in open_trades(sf)),
               Decimal("0"))
    return max(Decimal("0"), pool_capital(sf) - tied)


def account_state(sf, now: datetime) -> dict:
    opened = open_trades(sf)
    with sf() as s:
        recent = list(s.execute(select(Trade).where(
            Trade.strategy.in_(STRATEGIES), Trade.closed_at.isnot(None))
            .order_by(Trade.closed_at.desc()).limit(10)).scalars())
    return {
        "pool_value_usd": float(pool_capital(sf)),
        "available_cash_usd": float(available_cash(sf)),
        "realized_today_usd": float(realized_today(sf, now)),
        "open_positions": [{
            "underlying": (t.extra or {}).get("underlying"), "contract": t.symbol,
            "qty": int(t.qty), "entry_premium": float(t.entry_price),
            "opened_at": f"{to_et(t.opened_at):%Y-%m-%d %H:%M}" if t.opened_at else None,
        } for t in opened],
        "last_10_closed": [{
            "underlying": (t.extra or {}).get("underlying"),
            "right": (t.extra or {}).get("right"),
            "pnl_usd": float(t.realized_pnl_usd or 0),
            "exit_reason": (t.extra or {}).get("exit_reason"),
        } for t in recent],
    }


def _log_decision(deps: Deps, record: dict) -> None:
    try:
        deps.decisions_log.parent.mkdir(parents=True, exist_ok=True)
        with deps.decisions_log.open("a") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except Exception as e:  # noqa: BLE001 — logging must never break trading
        log.warning("stock_opt_decision_log_failed", error=str(e))


async def _chain(deps: Deps, ticker: str, price: float, now: datetime):
    """0–45 DTE, ±15% strikes — the full menu the model chooses from."""
    lo, hi = dte_window(now, 0, get_settings().stock_options_max_dte)
    chain = await deps.chain_fetcher(
        ticker, strike_lo=Decimal(str(round(price * 0.85, 2))),
        strike_hi=Decimal(str(round(price * 1.15, 2))), expiry_gte=lo, expiry_lte=hi)
    if deps.record_quotes:
        quote_log.record_chain(ticker, price, chain, now=now, src="scan")
    return _enrich_chain_with_bs_greeks(chain, spot=Decimal(str(price)), now=now)


async def record_quotes_pass(*, now: datetime | None = None, deps: Deps | None = None,
                             min_dte: int = 0, max_dte: int = 45) -> dict:
    """Snapshot every watchlist chain (0–45 DTE, ±15% strikes) into the quote log.
    No model, no orders — builds our own bid/ask history for later research."""
    deps = deps or Deps()
    now = now or datetime.now(UTC)
    lo, hi = dte_window(now, min_dte, max_dte)
    out = {}
    for ticker in deps.tickers():
        try:
            sq = await deps.stock_quote(ticker)
            px = float(sq.mid if sq.mid > 0 else (sq.ask or sq.bid))
            chain = await deps.chain_fetcher(
                ticker, strike_lo=Decimal(str(round(px * 0.85, 2))),
                strike_hi=Decimal(str(round(px * 1.15, 2))), expiry_gte=lo, expiry_lte=hi)
            out[ticker] = quote_log.record_chain(ticker, px, chain, now=now, src="recorder")
        except Exception as e:  # noqa: BLE001
            log.warning("option_quote_record_failed", ticker=ticker, error=str(e))
            out[ticker] = 0
    return out


BROKER_RETRIES = 3


async def _fill(deps: Deps, order, wait_s: float):
    """Wait for the fill; if it hasn't filled, cancel and read the final state.
    A broker timeout must never leave a live order behind (12-31: a 5 s read
    timeout skipped the cancel and the order filled 21 min later, untracked)."""
    try:
        res = await deps.wait(order.order_id, timeout_s=wait_s)
        if res.status == "filled":
            return res
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_wait_failed", order_id=order.order_id, error=str(e))
    for i in range(BROKER_RETRIES):
        try:
            await deps.cancel(order.order_id)
            break
        except Exception as e:  # noqa: BLE001 — already filled/cancelled also lands here
            log.warning("stock_opt_cancel_failed", order_id=order.order_id, error=str(e))
            await asyncio.sleep(2 * (i + 1))
    last: Exception | None = None
    for i in range(BROKER_RETRIES):
        try:
            return await deps.wait(order.order_id, timeout_s=10)
        except Exception as e:  # noqa: BLE001
            last = e
            await asyncio.sleep(2 * (i + 1))
    raise RuntimeError(f"order {order.order_id}: state unknown after cancel ({last})")


async def _snapshot(deps: Deps, ticker: str, now: datetime, market: dict, *, with_chain=True):
    q = await deps.stock_quote(ticker)
    price = float(q.mid if q.mid > 0 else (q.ask or q.bid))
    chain = await _chain(deps, ticker, price, now) if with_chain else None
    snap = await build_snapshot(ticker, now=now, chain=chain, benchmark=market.get("_spy"),
                                bars_fetcher=deps.bars_fetcher,
                                daily_fetcher=deps.daily_fetcher,
                                news_fetcher=deps.news_fetcher)
    snap["price"] = round(price, 2)
    snap["minutes_to_close"] = int(
        (market_hours.session_close_dt(now) - to_et(now)).total_seconds() // 60)
    return snap, price


def _public(market: dict) -> dict:
    return {k: v for k, v in market.items() if not k.startswith("_")}


# ----------------------------------------------------------------- entry

async def run_entry_scan(*, now: datetime | None = None, deps: Deps | None = None,
                         poster: Poster = _noop, log_poster: Poster = _noop) -> list[dict]:
    """One pass over the watchlist; the model decides per stock."""
    deps = deps or Deps()
    now = now or datetime.now(UTC)
    sf = deps.sf()
    et = to_et(now)

    if not deps.llm_ready():
        log.warning("stock_opt_model_not_configured")
        return [{"status": "model_not_configured"}]
    last_entry = (market_hours.session_close_dt(now) - EXPIRY_DAY_CLOSE_LEAD).time()
    if not (FIRST_ENTRY <= et.time() < last_entry):
        return [{"status": "outside_entry_window"}]
    if available_cash(sf) <= 0:
        return [{"status": "no_cash"}]

    market = await market_context(now=now, daily_fetcher=deps.daily_fetcher,
                                  quote_fetcher=deps.stock_quote)
    # Think in parallel (the server serves `local_llm_parallel` requests at once),
    # then act one stock at a time so each order sees the cash left after the last.
    sem = asyncio.Semaphore(max(1, get_settings().local_llm_parallel))

    async def think(ticker: str):
        async with sem:
            return await _decide(ticker, now=now, deps=deps, market=market)

    thoughts = await asyncio.gather(*(think(t) for t in deps.tickers()))
    results: list[dict] = []
    for th in thoughts:
        if th.get("raw") is None:
            results.append(th["result"])
            continue
        try:
            results.append(await _act(th, now=now, deps=deps, poster=poster))
        except Exception as e:  # noqa: BLE001 — one stock's failure must not stop the rest
            log.error("stock_opt_act_failed", ticker=th["ticker"], error=str(e))
            await log_poster(f"⚠️ Stock options {th['ticker']}: entry failed: {e}")
            results.append({"ticker": th["ticker"], "status": "act_failed", "error": str(e)})
    return results


async def _decide(ticker: str, *, now, deps: Deps, market: dict) -> dict:
    """Snapshot + model call for one stock (no orders)."""
    sf = deps.sf()
    record: dict = {"ts": now.isoformat(), "kind": "entry", "ticker": ticker,
                    "model": get_settings().local_llm_model}
    try:
        snap, price = await _snapshot(deps, ticker, now, market)
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_snapshot_failed", ticker=ticker, error=str(e))
        return {"result": {"ticker": ticker, "status": "data_failed", "error": str(e)}}
    account = account_state(sf, now)
    record.update(snapshot=snap, market=_public(market), account=account)
    try:
        raw, reasoning = _split(await deps.llm(brain.entry_prompt(snap, _public(market), account),
                                               system=brain.ENTRY_SYSTEM))
    except Exception as e:  # noqa: BLE001 — model down → no trade, never a fallback
        record.update(status="model_error", error=str(e))
        _log_decision(deps, record)
        log.warning("stock_opt_model_error", ticker=ticker, error=str(e))
        return {"result": {"ticker": ticker, "status": "model_error", "error": str(e)}}
    return {"ticker": ticker, "snap": snap, "price": price, "raw": raw,
            "reasoning": reasoning, "record": record}


async def _act(th: dict, *, now, deps: Deps, poster: Poster) -> dict:
    """Validate the model's decision against the cash left NOW and execute it."""
    s = get_settings()
    sf = deps.sf()
    ticker, snap, price, record = th["ticker"], th["snap"], th["price"], th["record"]
    d = brain.parse_entry(th["raw"], menu=snap.get("option_menu", []),
                          cash=float(available_cash(sf)), ticker=ticker)
    record.update(raw=th["raw"], reasoning=th["reasoning"], decision=d.to_dict())
    if d.action == "NO_TRADE":
        record["status"] = "rejected" if d.rejected else "no_trade"
        _log_decision(deps, record)
        return {"ticker": ticker, "status": record["status"], "rejected": d.rejected}

    limit = Decimal(str(d.limit_price))
    order = await deps.submit_limit(qty=d.quantity, occ_symbol=d.occ_symbol, side="buy",
                                    position_intent="buy_to_open", limit_price=limit)
    res = await _fill(deps, order, ENTRY_FILL_WAIT_S)
    filled = int(res.filled_qty or 0)
    if filled < 1 or res.filled_avg_price is None:
        record.update(status="entry_unfilled")
        _log_decision(deps, record)
        return {"ticker": ticker, "status": "entry_unfilled", "occ": d.occ_symbol}

    fill = Decimal(str(res.filled_avg_price))
    extra = {
        "underlying": ticker, "occ_symbol": d.occ_symbol, "right": d.right,
        "strike": d.strike, "expiry": d.expiry, "entry_underlying": price,
        "thesis": d.thesis, "price_action_read": d.price_action_read,
        "confidence": d.confidence, "exit_plan": d.exit_plan,
        "plan_history": [{"at": now.isoformat(), "plan": d.exit_plan, "why": "entry"}],
        "last_review_at": now.isoformat(), "model": s.local_llm_model,
        "limit": str(limit), "requested_qty": d.quantity, "adjusted": d.adjusted,
    }
    with sf() as sess:
        t = Trade(symbol=d.occ_symbol, asset_class="option", side="buy",
                  strategy=STRATEGY_CALL if d.right == "call" else STRATEGY_PUT,
                  qty=Decimal(filled), entry_price=fill, alpaca_order_id=order.order_id,
                  extra=extra)
        sess.add(t)
        sess.commit()
        trade_id = t.id
    record.update(status="opened", trade_id=trade_id, qty=filled, fill=str(fill))
    _log_decision(deps, record)
    log.info("stock_opt_opened", trade_id=trade_id, occ=d.occ_symbol, qty=filled, fill=str(fill))
    await poster(
        f"🟢 **Stock options #{trade_id}** — BUY {filled}× {ticker} ${d.strike:g} "
        f"{d.right.upper()} exp {date.fromisoformat(d.expiry):%b %-d} @ ${fill:.2f} "
        f"(cost ${fill * 100 * filled:,.0f}, confidence {d.confidence})\n"
        f"Chart: {d.price_action_read[:300]}\nWhy: {d.thesis[:300]}\n"
        f"Plan: {describe_plan(d.exit_plan, d.right)}")
    return {"ticker": ticker, "status": "opened", "trade_id": trade_id}


def describe_plan(plan: dict, right: str | None) -> str:
    parts = []
    for k, label in (("stop", "stop"), ("take_profit", "target")):
        leg = plan.get(k) or {}
        if leg.get("type") == "option_pct":
            parts.append(f"{label} {leg['value']:+g}% on the option")
        elif leg.get("type") == "underlying_price":
            parts.append(f"{label} stock at {leg['value']:g}")
        else:
            parts.append(f"no {label}")
    if plan.get("time_exit"):
        parts.append(f"time exit {plan['time_exit']}")
    parts.append(f"review every {plan.get('review_minutes', 30)} min")
    return " · ".join(parts)


# ----------------------------------------------------------------- exits

def plan_trigger(*, plan: dict, right: str, entry: Decimal, value: Decimal,
                 spot: float | None, now: datetime) -> str | None:
    """Does the model's own standing plan say sell now?"""
    chg = float(value / entry - 1) * 100 if entry > 0 else 0.0
    stop, tgt = plan.get("stop") or {}, plan.get("take_profit") or {}
    if stop.get("type") == "option_pct" and chg <= stop["value"]:
        return f"plan stop {chg:+.0f}% (≤ {stop['value']:+g}%)"
    if tgt.get("type") == "option_pct" and chg >= tgt["value"]:
        return f"plan target {chg:+.0f}% (≥ {tgt['value']:+g}%)"
    if spot is not None:
        below = (lambda lv: spot <= lv) if right == "call" else (lambda lv: spot >= lv)
        above = (lambda lv: spot >= lv) if right == "call" else (lambda lv: spot <= lv)
        if stop.get("type") == "underlying_price" and below(stop["value"]):
            return f"plan stop: stock {spot:.2f} through {stop['value']:g}"
        if tgt.get("type") == "underlying_price" and above(tgt["value"]):
            return f"plan target: stock {spot:.2f} reached {tgt['value']:g}"
    te = plan.get("time_exit")
    if te:
        try:
            when = datetime.strptime(te[:16], "%Y-%m-%d %H:%M").replace(tzinfo=ET)
            if now >= when:
                return f"plan time exit {te}"
        except ValueError:
            pass
    return None


ORPHAN_GRACE = timedelta(minutes=4)
_untracked_since: dict[str, datetime] = {}


async def adopt_orphans(*, now: datetime, deps: Deps, log_poster: Poster = _noop) -> list[dict]:
    """Long option positions on watchlist stocks that no open trade owns (an order
    that filled after the engine lost track of it) are adopted so the model manages
    them and the expiry-day close applies. A position must be untracked on two
    sweeps ≥ 4 min apart, so an entry still being recorded is never grabbed."""
    tickers = set(deps.tickers())
    with deps.sf()() as s:
        tracked = set(s.execute(select(Trade.symbol).where(Trade.closed_at.is_(None))).scalars())
    seen = set()
    out = []
    for p in await deps.positions():
        if "option" not in str(p.asset_class).lower() or p.qty <= 0 or p.symbol in tracked:
            continue
        try:
            und, exp, right, strike = alpaca_client.parse_occ_symbol(p.symbol)
        except ValueError:
            continue
        if und not in tickers:
            continue
        seen.add(p.symbol)
        first = _untracked_since.setdefault(p.symbol, now)
        if now - first < ORPHAN_GRACE:
            continue
        plan = brain.normalize_plan({})
        extra = {"underlying": und, "occ_symbol": p.symbol, "right": right,
                 "strike": float(strike), "expiry": exp.isoformat(), "entry_underlying": None,
                 "thesis": "(adopted: filled after the engine lost track of the order)",
                 "price_action_read": "", "confidence": None, "exit_plan": plan,
                 "plan_history": [{"at": now.isoformat(), "plan": plan, "why": "adopted"}],
                 "last_review_at": (now - timedelta(days=1)).isoformat(),   # review now
                 "model": get_settings().local_llm_model, "adopted_orphan": True}
        with deps.sf()() as s:
            t = Trade(symbol=p.symbol, asset_class="option", side="buy",
                      strategy=STRATEGY_CALL if right == "call" else STRATEGY_PUT,
                      qty=Decimal(int(p.qty)), entry_price=Decimal(str(p.avg_entry_price)),
                      extra=extra)
            s.add(t)
            s.commit()
            tid = t.id
        _untracked_since.pop(p.symbol, None)
        log.warning("stock_opt_orphan_adopted", trade_id=tid, occ=p.symbol, qty=str(p.qty))
        await log_poster(f"⚠️ Stock options: untracked position {int(p.qty)}× {p.symbol} "
                         f"adopted as #{tid} — the model will manage it from here.")
        out.append({"trade_id": tid, "status": "adopted"})
    for sym in list(_untracked_since):
        if sym not in seen:
            _untracked_since.pop(sym)
    return out


async def run_exit_sweep(*, now: datetime | None = None, deps: Deps | None = None,
                         poster: Poster = _noop, log_poster: Poster = _noop) -> list[dict]:
    deps = deps or Deps()
    now = now or datetime.now(UTC)
    results = []
    try:
        results += await adopt_orphans(now=now, deps=deps, log_poster=log_poster)
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_orphan_check_failed", error=str(e))
    market: dict | None = None
    for t in open_trades(deps.sf()):
        try:
            if market is None:
                market = await market_context(now=now, daily_fetcher=deps.daily_fetcher,
                                              quote_fetcher=deps.stock_quote)
            results.append(await _manage(t, now=now, deps=deps, market=market, poster=poster))
        except Exception as e:  # noqa: BLE001 — one bad position must not stop the sweep
            log.error("stock_opt_manage_failed", trade_id=t.id, error=str(e))
            await log_poster(f"⚠️ Stock options #{t.id}: exit check failed: {e}")
            results.append({"trade_id": t.id, "status": "error", "error": str(e)})
    return results


async def _manage(t: Trade, *, now, deps: Deps, market: dict, poster: Poster) -> dict:
    extra = dict(t.extra or {})
    occ = extra.get("occ_symbol", t.symbol)
    q = await deps.quote_fetcher(occ)
    if q is None:
        return {"trade_id": t.id, "status": "no_quote"}
    entry = Decimal(str(t.entry_price))
    value = q.bid if q.bid > 0 else q.mid            # what it could actually sell for
    try:
        spot = float((await deps.stock_quote(extra["underlying"])).mid)
    except Exception:  # noqa: BLE001
        spot = None
    et = to_et(now)

    # fixed rule: never carry an expiring option into the close
    if date.fromisoformat(extra["expiry"]) <= et.date() and \
            et >= market_hours.session_close_dt(now) - EXPIRY_DAY_CLOSE_LEAD:
        return await _sell(t, q=q, qty=int(t.qty), limit=None, reason="expiry-day close",
                           deps=deps, poster=poster)

    reason = plan_trigger(plan=extra.get("exit_plan") or {}, right=extra.get("right"),
                          entry=entry, value=value, spot=spot, now=now)
    if reason:
        return await _sell(t, q=q, qty=int(t.qty), limit=None, reason=reason, deps=deps,
                           poster=poster)

    plan = extra.get("exit_plan") or {}
    last = datetime.fromisoformat(extra.get("last_review_at") or t.opened_at.isoformat())
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    if now - last < timedelta(minutes=plan.get("review_minutes", 30)):
        return {"trade_id": t.id, "status": "held", "value": str(value)}
    return await _review(t, q=q, extra=extra, entry=entry, value=value, now=now, deps=deps,
                         market=market, poster=poster)


async def _review(t: Trade, *, q, extra, entry, value, now, deps: Deps, market: dict,
                  poster: Poster) -> dict:
    sf = deps.sf()
    record = {"ts": now.isoformat(), "kind": "review", "trade_id": t.id,
              "ticker": extra["underlying"], "model": get_settings().local_llm_model}
    try:
        snap, _ = await _snapshot(deps, extra["underlying"], now, market, with_chain=False)
        position = {k: extra.get(k) for k in ("right", "strike", "expiry", "thesis",
                                              "price_action_read", "exit_plan",
                                              "entry_underlying", "confidence")}
        position.update(contract=t.symbol, qty=int(t.qty), entry_premium=float(entry),
                        bid=float(q.bid), ask=float(q.ask),
                        pnl_pct=round(float(value / entry - 1) * 100, 1),
                        opened_at=f"{to_et(t.opened_at):%Y-%m-%d %H:%M}")
        account = account_state(sf, now)
        raw, reasoning = _split(await deps.llm(brain.review_prompt(position, snap, account),
                                               system=brain.REVIEW_SYSTEM))
    except Exception as e:  # noqa: BLE001 — no review → its standing plan still applies
        record.update(status="review_error", error=str(e))
        _log_decision(deps, record)
        return {"trade_id": t.id, "status": "review_error", "error": str(e)}

    r = brain.parse_review(raw)
    record.update(snapshot=snap, position=position, raw=raw, reasoning=reasoning,
                  decision=r.decision, reason=r.reason, exit_plan=r.exit_plan,
                  quantity=r.quantity)
    _log_decision(deps, record)
    with sf() as sess:
        row = sess.get(Trade, t.id)
        ex = dict(row.extra or {})
        ex["last_review_at"] = now.isoformat()
        if r.decision == "UPDATE_PLAN" and r.exit_plan:
            ex["exit_plan"] = r.exit_plan
            ex["plan_history"] = [*ex.get("plan_history", []),
                                  {"at": now.isoformat(), "plan": r.exit_plan, "why": r.reason}]
        row.extra = ex
        sess.commit()
    if r.decision == "SELL":
        qty = min(r.quantity or int(t.qty), int(t.qty))
        return await _sell(t, q=q, qty=qty, limit=r.limit_price, reason=f"model: {r.reason}",
                           deps=deps, poster=poster)
    if r.decision == "UPDATE_PLAN":   # not posted: Discord gets only trades opened/closed
        log.info("stock_opt_plan_updated", trade_id=t.id,
                 plan=describe_plan(r.exit_plan, extra.get("right")), why=r.reason[:300])
    return {"trade_id": t.id, "status": r.decision.lower()}


async def _sell(t: Trade, *, q, qty: int, limit: float | None, reason: str, deps: Deps,
                poster: Poster) -> dict:
    """Sell `qty` of the position. Model-specified limit, else a quick limit; any
    unfilled remainder goes at market (an exit the model asked for must happen)."""
    occ = (t.extra or {}).get("occ_symbol", t.symbol)
    px = Decimal(str(limit)) if limit else exit_limit(q)
    order = await deps.submit_limit(qty=qty, occ_symbol=occ, side="sell",
                                    position_intent="sell_to_close", limit_price=px)
    res = await _fill(deps, order, EXIT_FILL_WAIT_S)
    filled = int(res.filled_qty or 0)
    proceeds = Decimal(str(res.filled_avg_price or 0)) * filled
    if filled < qty:
        m = await deps.submit_market_sell(qty=qty - filled, occ_symbol=occ, limit_price=q.bid)
        mres = await deps.wait(m.order_id, timeout_s=30)
        mf = int(mres.filled_qty or 0)
        proceeds += Decimal(str(mres.filled_avg_price or 0)) * mf
        filled += mf
    if filled < 1:
        log.error("stock_opt_exit_unfilled", trade_id=t.id, qty=qty)
        return {"trade_id": t.id, "status": "exit_unfilled"}

    exit_px = (proceeds / filled).quantize(Decimal("0.0001"))
    entry = Decimal(str(t.entry_price))
    pnl = (exit_px - entry) * 100 * filled
    held = int(t.qty)
    with deps.sf()() as sess:
        row = sess.get(Trade, t.id)
        ex = dict(row.extra or {})
        if filled >= held:              # whole position closed
            row.exit_price, row.realized_pnl_usd = exit_px, pnl
            row.closed_at = datetime.now(UTC)
            ex["exit_reason"] = reason
            row.extra = ex
            closed_id = row.id
        else:                           # partial: book the sold part as its own row
            row.qty = Decimal(held - filled)
            part = Trade(symbol=row.symbol, asset_class=row.asset_class, side=row.side,
                         strategy=row.strategy, qty=Decimal(filled), entry_price=row.entry_price,
                         exit_price=exit_px, realized_pnl_usd=pnl, opened_at=row.opened_at,
                         closed_at=datetime.now(UTC), alpaca_order_id=order.order_id,
                         extra={**ex, "exit_reason": reason, "partial_of": row.id})
            sess.add(part)
            sess.flush()
            closed_id = part.id
        sess.commit()
    log.info("stock_opt_sold", trade_id=t.id, qty=filled, reason=reason, exit=str(exit_px),
             pnl=str(pnl))
    ex = t.extra or {}
    rest = f" ({held - filled} still open)" if filled < held else ""
    await poster(
        f"{'✅' if pnl > 0 else '🔴'} **Stock options #{t.id}** — SOLD {filled}× "
        f"{ex.get('underlying')} ${ex.get('strike')} {str(ex.get('right', '')).upper()} "
        f"@ ${exit_px:.2f} (bought ${entry:.2f}) → **{'+' if pnl >= 0 else '−'}"
        f"${abs(pnl):,.0f}**{rest}\nReason: {reason[:300]}")
    return {"trade_id": t.id, "status": "closed" if filled >= held else "partial",
            "closed_row": closed_id, "reason": reason, "pnl": str(pnl)}
