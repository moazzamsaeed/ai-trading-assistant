"""Iron-condor exit monitor.

Runs every few minutes during RTH. For each open SPY iron-condor `trades`
row, fetches fresh quotes for the four legs, computes the current exit
debit, and submits a closing order when any of these fire:

- **1.5× stop loss**: exit when current debit ≥ 2.5 × credit_received
  (running loss is 1.5× the credit collected; the validated condor stop)
- **Profit target** (OPT-IN, default OFF — `condor_profit_target_pct`): bank a
  share of max profit early instead of holding for full credit, optionally gated
  on the session's opening range. Measured as variance reduction, NOT extra
  return — see [project_condor_whipsaw_verdict].
- **Force close at/after 15:45 ET**: time-based; we never hold past close
  (≈ the backtest's close settlement). With no profit target the condor's edge is
  full-credit expiries, so we hold winners to the force-close. SMART variant: at
  the deadline we only actually close when SPY is near a short strike (pin/breach
  risk); a condor comfortably inside its shorts is left to EXPIRE worthless for
  free rather than paying the 4-leg exit spread. Loss-cut exits always close.

P&L per contract = entry_credit - exit_debit (positive = profit).
On fill, the `trades` row is updated with exit_price, realized_pnl_usd,
and closed_at.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, time
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from agents.options.condor_engine import STOP_MULT, stop_breached
from integrations import alpaca_client
from integrations.alpaca_client import OptionQuote, OrderResult
from trademaster.config import get_settings
from trademaster.db import Trade, make_session_factory
from trademaster.logging import get_logger
from trademaster.market_hours import force_close_after
from trademaster.timeutils import to_et

log = get_logger(__name__)

STRATEGY_NAME = "spy_0dte_ic"
# Primary force-close moved 15:50 → 15:45 (2026-08-17): the 15:45 sweep force-closes
# via the clock check below, while the full position is still held and quotes are
# live — before the broker starts pre-processing 0DTE expiry (which desynced #150's
# close). The explicit 15:50 scheduler job remains as a safety-net retry.
# Normal-day value. The live deadline is market_hours.force_close_after(day) — the
# session close − 15m — so a 13:00 half day force-closes at 12:45, not after the bell.
FORCE_CLOSE_AFTER = time(15, 45)
# Smart force-close band: at the deadline, only close when SPY is within this
# fraction of a short strike (or already breached) — otherwise let the condor
# expire worthless for free instead of paying the exit spread on a clean winner.
FORCE_CLOSE_NEAR_STRIKE_PCT = 0.003  # 0.3% ≈ $2.3 on SPY at 770

# Statuses in which an order is already off the book — no point cancelling. Any
# other status (`new`, `accepted`, `pending_new`, `partially_filled`, …) means the
# order may still be live and holding quantity, so an unfilled close in one of
# those states is cancelled. Mirrors alpaca_client._TERMINAL_ORDER_STATUSES minus
# `filled` (a filled close is handled on its own branch).
_DEAD_ORDER_STATUSES = frozenset(
    {"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced", "suspended"}
)


# ----------------- helpers -----------------


def _open_iron_condor_trades(session: Session) -> list[Trade]:
    stmt = select(Trade).where(
        Trade.strategy == STRATEGY_NAME, Trade.closed_at.is_(None)
    )
    return list(session.execute(stmt).scalars())


def _occ_strike(occ: str | None) -> Decimal | None:
    """Strike from an OCC symbol (last 8 digits / 1000), or None if unparseable."""
    if not occ or len(occ) < 8 or not occ[-8:].isdigit():
        return None
    return Decimal(occ[-8:]) / Decimal("1000")


def _near_short_strike(
    spot: Decimal | None, short_put_occ: str | None, short_call_occ: str | None,
    pct: float = FORCE_CLOSE_NEAR_STRIKE_PCT,
) -> bool:
    """True if SPY is within `pct` of a short strike (or already through one) — the
    only regime where force-closing beats letting the condor expire. FAIL-SAFE: an
    unknown spot (feed blip) or unparseable strikes return True, so we close rather
    than gamble on a position we can't evaluate."""
    if spot is None:
        return True
    sp = _occ_strike(short_put_occ)
    sc = _occ_strike(short_call_occ)
    if sp is None or sc is None:
        return True
    spot = Decimal(str(spot))
    band = Decimal(str(pct))
    return spot <= sp * (Decimal("1") + band) or spot >= sc * (Decimal("1") - band)


#: Minutes from the 10:00 ET entry to the 15:45 force-close deadline.
SESSION_MINUTES = 345.0


def _stop_arm_depth(now: datetime) -> float:
    """Required breach depth (fraction of the strike) for the stop to arm.

    Linearly scaled by time remaining to the force-close deadline: deep early,
    shallow late. Both config values 0 → returns 0.0, i.e. arm at the touch,
    which is the pre-existing behaviour.
    """
    s = get_settings()
    hi = s.condor_stop_arm_through_pct_open
    lo = s.condor_stop_arm_through_pct_close
    if hi <= 0 and lo <= 0:
        return 0.0
    et = to_et(now)
    fca = force_close_after(et.date())  # close − 15m (12:45 on a half day)
    deadline = et.replace(hour=fca.hour, minute=fca.minute, second=0, microsecond=0)
    mtc = max((deadline - et).total_seconds() / 60.0, 0.0)
    frac = min(mtc / SESSION_MINUTES, 1.0)
    return lo + (hi - lo) * frac


def _through_short_strike(
    spot: Decimal | None, short_put_occ: str | None, short_call_occ: str | None,
    depth: float,
) -> bool:
    """True once SPY is `depth` (fraction of strike) THROUGH a short strike.

    depth = 0 is identical to _near_short_strike with band 0 (arms at the touch).
    FAIL-SAFE: unknown spot or unparseable strikes → True, so a blind quote still
    cuts rather than silently holding a losing position.
    """
    if spot is None:
        return True
    sp = _occ_strike(short_put_occ)
    sc = _occ_strike(short_call_occ)
    if sp is None or sc is None:
        return True
    spot = Decimal(str(spot))
    d = Decimal(str(depth))
    return spot <= sp * (Decimal("1") - d) or spot >= sc * (Decimal("1") + d)


async def spot_near_any_open_condor(
    *,
    stock_fetcher: Callable[..., object] = alpaca_client.get_latest_stock_quote,
    session_factory: Callable[[], Session] | None = None,
    band_pct: float | None = None,
) -> dict | None:
    """TIER-1 cheap proximity check. One SPY quote, NO option chain.

    Returns a summary dict when at least one open condor has SPY within
    `band_pct` of a short strike (or already through it) — i.e. when the
    expensive tier-2 sweep is worth running — and None otherwise.

    The point is precision, not speed for its own sake: the stop de-bounce
    (condor_stop_persist_seconds) measures how long a breach has HELD, and at a
    2-minute sweep that is only 2-3 coarse samples. Polling spot every 15s and
    escalating only on proximity makes the de-bounce exact while leaving the
    chain untouched for the ~95% of the session that is nowhere near a strike.

    Deliberately returns None on any failure: tier-1 is an accelerator, never
    the thing that decides. The scheduled tier-2 sweep remains the safety net.
    """
    if band_pct is None:
        band_pct = get_settings().condor_tier1_band_pct
    factory = session_factory or make_session_factory()
    with factory() as session:
        trades = _open_iron_condor_trades(session)
        # read the legs inside the session; the rows detach afterwards
        # Skip trades already legged out: the sweep returns assignment_closed_already
        # for them, so escalating is pure churn (2026-10-30 #202 escalated every 15s
        # from its 12:54 stop until the 16:03 settlement).
        legs = [
            (t.id, (t.extra or {}).get("short_put"), (t.extra or {}).get("short_call"))
            for t in trades
            if not (t.extra or {}).get("assignment_legs_closed")
        ]
    if not legs:
        return None                      # nothing open: not even a quote needed

    spot = await _fetch_spot(stock_fetcher, None)
    if spot is None:
        # A blind quote must not silently suppress tier-2; escalate so the
        # full sweep can apply its own fail-safes.
        return {"spot": None, "reason": "spot_unavailable", "trade_ids": [i for i, _, _ in legs]}

    near = [
        tid for tid, sp, sc in legs
        if _near_short_strike(spot, sp, sc, band_pct)
    ]
    if not near:
        return None
    return {"spot": str(spot), "band_pct": band_pct, "trade_ids": near}


def _stop_persist_ok(
    trade: Trade, now: datetime, armed: bool, factory: Callable[[], Session],
) -> bool:
    """De-bounce the stop: has the condition held continuously long enough?

    Tracks the instant the stop condition was FIRST seen on `trade.extra` and
    clears it the moment the condition lapses, so only an uninterrupted breach
    accumulates. Returns True when the stop may fire.

    0 seconds configured → returns `armed` unchanged, i.e. fire on first
    observation. It must NOT return True here regardless of `armed`, or the
    distance-aware suppression is silently destroyed.
    """
    need = get_settings().condor_stop_persist_seconds
    if need <= 0:
        return armed
    extra = trade.extra or {}
    prev = extra.get("stop_armed_since")

    def _write(value: str | None) -> None:
        try:
            with factory() as s:
                row = s.get(Trade, trade.id)
                if row is not None:
                    ex = dict(row.extra or {})
                    if value is None:
                        ex.pop("stop_armed_since", None)
                    else:
                        ex["stop_armed_since"] = value
                    row.extra = ex
                    s.commit()
            trade.extra = {**extra, **({} if value is None else
                                       {"stop_armed_since": value})}
            if value is None:
                trade.extra.pop("stop_armed_since", None)
        except Exception as e:  # noqa: BLE001 — de-bounce state is best-effort
            log.warning("exit_monitor_persist_write_failed",
                        trade_id=trade.id, error=str(e))

    if not armed:
        if prev is not None:
            log.info("exit_monitor_stop_persist_reset", trade_id=trade.id)
            _write(None)
        return False

    if prev is None:
        _write(now.isoformat())
        log.info("exit_monitor_stop_persist_start", trade_id=trade.id,
                 need_seconds=need)
        return False
    try:
        since = datetime.fromisoformat(str(prev))
    except ValueError:
        _write(now.isoformat())
        return False
    held = (now - since).total_seconds()
    if held < need:
        log.info("exit_monitor_stop_persist_waiting", trade_id=trade.id,
                 held_seconds=int(held), need_seconds=need)
        return False
    log.info("exit_monitor_stop_persist_confirmed", trade_id=trade.id,
             held_seconds=int(held))
    return True


async def _fetch_spot(stock_fetcher, trade_id) -> Decimal | None:
    """Best-effort SPY spot for the near-strike gates. Returns None on a feed blip;
    callers pass None to _near_short_strike, which FAIL-SAFEs to 'near' (→ close)."""
    try:
        q = await stock_fetcher("SPY")
        if q is not None:
            return q.mid if getattr(q, "mid", None) and q.mid > 0 else (q.bid or q.ask)
    except Exception as e:  # noqa: BLE001 — feed blip → caller fails safe
        log.warning("exit_monitor_spot_fetch_failed", trade_id=trade_id, error=str(e))
    return None


def _format_legout_alert(trade, closed: list[dict], reason: str | None) -> str | None:
    """Real-time #signals alert when the single-leg stop / assignment config legs out a
    short (the single-leg path was previously SILENT vs the MLEG path's EXIT alert)."""
    if not closed:
        return None
    reason_text = {
        "stop_loss_1.5x": "🛑 stop loss — SPY breached a short",
        "daily_loss_cap": "🛑 daily loss cap hit",
        "force_close_15:50": "⏰ close-time leg-out (assignment protection)",
        "force_close": "⏰ close-time leg-out (assignment protection)",
    }.get(reason or "", (
        "✅ profit target hit — banked the gain early"
        if (reason or "").startswith(("profit_target", "profit_trail"))
        else f"leg-out ({reason})"
    ))
    qty = trade.qty
    credit = Decimal(str(trade.entry_price))
    buyback = sum(Decimal(str(c["fill"])) for c in closed if c.get("fill"))
    # Estimated realized: credit − buyback of the closed shorts, longs assumed to expire
    # (usual case). Final P&L is booked by the 16:03 reconciler off the actual fills.
    est = ((credit / Decimal("100")) - buyback) * Decimal("100") * Decimal(str(qty))
    legs_txt = ", ".join(
        f"{c['side']} @ ${c['fill']}" for c in closed if c.get("fill")
    ) or "short leg(s)"
    word = "profit" if est >= 0 else "loss"
    return (
        f"🚨 **SPY condor #{trade.id} CLOSED — {reason_text}**\n"
        f"Bought back {legs_txt} (single-leg); longs + any OTM short left to expire.\n"
        f"Estimated {word}: **${abs(est):,.0f}** (final at 16:03 settlement)."
    )


async def _assignment_leg_out(
    trade, *, spot, legs, chain, closer, waiter, buf, fill_timeout_s, factory,
    close_all: bool = False, reason: str | None = None,
    long_seller: Callable[..., object] | None = None,
) -> dict:
    """Buy back short leg(s) via single-leg market orders — the reliable unwind (each
    leg hits its own deep book, unlike the 4-leg MLEG combo). Longs are left to expire;
    the reconciler prices the residual off the fills. Records the buybacks; does NOT
    mark the trade closed. Emits a real-time #signals close alert (signal_text).

    Assignment config (close_all=False): close only shorts near/ITM (within `buf`) so a
    physically-settled short can't assign — comfortably-OTM shorts expire free.
    Stop fallback (close_all=True): flatten BOTH shorts to actually cut a losing trade
    when the MLEG close failed. FAIL-SAFE: unknown spot/strike → close the leg."""
    short_put, long_put, short_call, long_call = legs
    paired_long = {short_put: long_put, short_call: long_call}
    band = Decimal(str(buf))
    spot_d = Decimal(str(spot)) if spot is not None else None
    closed: list[dict] = []
    longs_sold: list[dict] = []
    for occ, is_put in ((short_put, True), (short_call, False)):
        strike = _occ_strike(occ)
        if close_all or strike is None or spot_d is None:
            near = True  # flatten-all, or fail-safe (can't evaluate → close it)
        else:
            near = (spot_d <= strike * (Decimal("1") + band)) if is_put \
                else (spot_d >= strike * (Decimal("1") - band))
        if not near:
            continue
        q = _quote_by_occ(chain, occ)
        ref = (q.ask if q and getattr(q, "ask", None) else Decimal("0"))
        order = await closer(qty=int(Decimal(str(trade.qty))), occ_symbol=occ, limit_price=ref)
        final = await waiter(order.order_id, timeout_s=fill_timeout_s)
        closed.append({
            "occ": occ, "side": "put" if is_put else "call",
            "order_id": order.order_id, "status": final.status,
            "fill": str(final.filled_avg_price) if final.filled_avg_price else None,
        })
        log.info(
            "exit_monitor_assignment_leg_out", trade_id=trade.id, occ=occ,
            side="put" if is_put else "call", status=final.status,
            fill=str(final.filled_avg_price) if final.filled_avg_price else None,
        )
        # Recover the paired LONG's residual value instead of letting it expire.
        # Only on loss-cuts: the stop fires with SPY at/through the short, so the
        # long is just the wing width further out and still carries premium
        # ($186/stop measured over the 11 stop-outs to 2026-10-22). At the 15:45
        # assignment leg-out the position is usually a winner and the longs really
        # are worthless, so selling them there would just pay spread for nothing.
        if long_seller is not None:
            lg = paired_long.get(occ)
            if lg:
                lq = _quote_by_occ(chain, lg)
                lref = (lq.bid if lq and getattr(lq, "bid", None) else Decimal("0"))
                try:
                    lo = await long_seller(
                        qty=int(Decimal(str(trade.qty))), occ_symbol=lg,
                        limit_price=lref,
                    )
                    lfin = await waiter(lo.order_id, timeout_s=fill_timeout_s)
                    longs_sold.append({
                        "occ": lg, "side": "put" if is_put else "call",
                        "order_id": lo.order_id, "status": lfin.status,
                        "fill": (str(lfin.filled_avg_price)
                                 if lfin.filled_avg_price else None),
                    })
                    log.info(
                        "exit_monitor_long_leg_sold", trade_id=trade.id, occ=lg,
                        status=lfin.status,
                        fill=(str(lfin.filled_avg_price)
                              if lfin.filled_avg_price else None),
                    )
                except Exception as e:  # noqa: BLE001
                    # The short is already flat — that is the risk-critical half.
                    # A failed long sale just leaves it to expire, i.e. the old
                    # behaviour, so never let it break the unwind.
                    log.warning("exit_monitor_long_leg_sell_failed",
                                trade_id=trade.id, occ=lg, error=str(e))
    with factory() as s:
        row = s.get(Trade, trade.id)
        if row is not None:
            # Trade.extra is a plain JSON column (no MutableDict) — must reassign a NEW
            # dict, or SQLAlchemy won't detect the change and the write is lost (the bug
            # that dropped this record on the first live leg-out, 2026-09-14).
            ex = dict(row.extra or {})
            ex["assignment_legs_closed"] = closed
            if longs_sold:
                # The reconciler prices the residual off these fills, so a sold
                # long must be recorded or its recovered premium is lost.
                ex["long_legs_sold"] = longs_sold
            row.extra = ex
            s.commit()
    result = {
        "trade_id": trade.id, "status": "assignment_closed",
        "legs_closed": [c["side"] for c in closed],
        "longs_sold": [c["side"] for c in longs_sold],
        # Carry WHAT triggered this leg-out. Three callers reach here — the 15:45
        # deadline, the stop fallback, and the profit target — and without this
        # the journal and the result dict cannot tell them apart (the exit_reason
        # on the trade row is later overwritten by the reconciler's own label).
        "reason": reason,
    }
    alert = _format_legout_alert(trade, closed, reason)
    if alert:
        result["signal_text"] = alert
    return result


def _quote_by_occ(chain: list[OptionQuote], occ: str) -> OptionQuote | None:
    for q in chain:
        if q.occ_symbol == occ:
            return q
    return None


def _compute_exit_debit_per_contract(
    *,
    chain: list[OptionQuote],
    short_put_occ: str,
    long_put_occ: str,
    short_call_occ: str,
    long_call_occ: str,
) -> Decimal | None:
    """Net debit per contract to close the iron condor at current quotes.

    Closing = buy back shorts (pay ask) + sell longs (receive bid).
    Returns None if any leg's quote is missing.
    """
    sp = _quote_by_occ(chain, short_put_occ)
    lp = _quote_by_occ(chain, long_put_occ)
    sc = _quote_by_occ(chain, short_call_occ)
    lc = _quote_by_occ(chain, long_call_occ)
    if not all((sp, lp, sc, lc)):
        return None
    # Use ask for buy-backs and bid for sells (conservative — assumes we pay spread).
    cost_per_share = (sp.ask + sc.ask) - (lp.bid + lc.bid)
    return (cost_per_share * Decimal("100")).quantize(Decimal("0.01"))


async def _opening_range_pct(
    trade: Trade,
    bars_fetcher: Callable[..., object],
    factory: Callable[[], Session],
) -> float | None:
    """SPY's 09:30-10:00 high-low as a % of the opening price — "how much did it
    move from the start". Fixed once 10:00 passes, so it is computed ONCE per
    trade and cached in trade.extra rather than refetched on every 5-min sweep.
    Returns None if bars are unavailable (caller then skips the gate).
    """
    extra = trade.extra or {}
    cached = extra.get("opening_range_pct")
    if cached is not None:
        try:
            return float(cached)
        except (TypeError, ValueError):
            pass
    try:
        bars = await bars_fetcher("SPY", timeframe_minutes=5, limit=30)
    except Exception as e:  # noqa: BLE001 — feed blip; caller skips the gate
        log.warning("exit_monitor_opening_range_failed", trade_id=trade.id, error=str(e))
        return None
    lo, hi, op = None, None, None
    for b in bars or []:
        hm = to_et(b.timestamp).strftime("%H:%M")
        if not ("09:30" <= hm < "10:00"):
            continue
        h, low, o = float(b.high), float(b.low), float(b.open)
        hi = h if hi is None else max(hi, h)
        lo = low if lo is None else min(lo, low)
        if op is None:
            op = o
    if lo is None or hi is None or not op:
        return None
    pct = (hi - lo) / op * 100.0
    # persist so later sweeps (and the day-end report) reuse it
    try:
        with factory() as session:
            row = session.get(Trade, trade.id)
            if row is not None:
                row.extra = {**(row.extra or {}), "opening_range_pct": f"{pct:.3f}"}
                session.commit()
    except Exception as e:  # noqa: BLE001 — caching is best-effort
        log.warning("exit_monitor_opening_range_cache_failed",
                    trade_id=trade.id, error=str(e))
    return pct


def _profit_target_debit(credit_received: Decimal, qty: int | None) -> Decimal | None:
    """Debit at which the profit target fires, or None when both are disabled.

    Two independent targets, either or both:
      pct — bank `pct` of max profit, i.e. buy back for (1 - pct) x credit.
      usd — bank a fixed dollar amount across all contracts, i.e. buy back for
            credit - usd/qty.

    With both set, whichever is reached FIRST wins. The debit FALLS as profit
    accrues, so "first" is the HIGHER threshold.
    """
    s = get_settings()
    candidates: list[Decimal] = []
    if s.condor_profit_target_pct > 0:
        candidates.append((Decimal("1") - s.condor_profit_target_pct) * credit_received)
    if s.condor_profit_target_usd > 0 and qty:
        candidates.append(credit_received - (s.condor_profit_target_usd / Decimal(str(qty))))
    if not candidates:
        return None
    # A non-positive threshold means the target is unreachable (e.g. a $500 goal
    # on a credit that cannot yield $500) — treat it as no target for this trade.
    best = max(candidates)
    return best.quantize(Decimal("0.01")) if best > 0 else None


def _trail_rung(profit: Decimal) -> Decimal | None:
    """Highest ladder rung this profit has reached, or None if below the first.

    Rungs are start, start+step, start+2*step, … Pure function so the ladder
    maths is testable without a DB.
    """
    s = get_settings()
    start, step = s.condor_profit_trail_usd, s.condor_profit_trail_step_usd
    if start <= 0 or step <= 0 or profit < start:
        return None
    steps = int((profit - start) / step)
    return start + (Decimal(steps) * step)


def _trail_floor(trade: Trade, profit: Decimal, factory: Callable[[], Session]
                 ) -> Decimal | None:
    """Ratchet the locked floor on `trade` and return it.

    The floor only ever moves UP, so it must survive between 5-minute sweeps —
    it is persisted on trade.extra. Returns the floor to compare profit against,
    or None while profit has never reached the first rung.
    """
    rung = _trail_rung(profit)
    extra = trade.extra or {}
    prev = extra.get("profit_trail_floor")
    prev_d = None
    if prev is not None:
        try:
            prev_d = Decimal(str(prev))
        except Exception:  # noqa: BLE001 — corrupt value: re-derive from scratch
            prev_d = None
    best = max([v for v in (rung, prev_d) if v is not None], default=None)
    if best is None:
        return None
    if prev_d is None or best > prev_d:
        # ratchet up — persist so a later sweep cannot lose the lock
        try:
            with factory() as session:
                row = session.get(Trade, trade.id)
                if row is not None:
                    row.extra = {**(row.extra or {}), "profit_trail_floor": str(best)}
                    session.commit()
            trade.extra = {**extra, "profit_trail_floor": str(best)}
        except Exception as e:  # noqa: BLE001 — losing the ratchet is not fatal
            log.warning("exit_monitor_trail_persist_failed",
                        trade_id=trade.id, error=str(e))
        log.info("exit_monitor_trail_ratchet", trade_id=trade.id,
                 profit=str(profit), floor=str(best))
    return best


def _profit_target_applies(open_range_pct: float | None) -> bool:
    """Is the profit target in scope for this session's opening range?

    No threshold configured → every day. Unknown range (feed failure) → False,
    so a missing quote never silently changes exit behaviour.
    """
    s = get_settings()
    thr = s.condor_profit_target_open_range_pct
    if thr <= 0:
        return True
    if open_range_pct is None:
        return False
    return (open_range_pct <= thr) if s.condor_profit_target_on_quiet else (
        open_range_pct >= thr)


def _decide_exit(
    *,
    credit_received: Decimal,
    exit_debit: Decimal,
    force: bool,
    daily_loss_cap_per_contract: Decimal | None = None,
    profit_target_debit: Decimal | None = None,
) -> tuple[bool, str]:
    """Return (should_exit, reason) — a 1.5×-credit intraday stop + force-close,
    plus an OPT-IN profit target (off by default; see condor_profit_target_pct).
    Stop fires when buy-back debit ≥ credit × (1 + STOP_MULT).

    `profit_target_debit`, when supplied, fires once the buy-back debit has
    fallen to it — banking part of the max profit instead of holding for full
    credit. Checked BEFORE the loss exits: the two conditions are mutually
    exclusive (one needs the debit low, the others need it high), so the order
    only matters for clarity.

    `daily_loss_cap_per_contract` (option B) is a hard per-contract loss ceiling
    derived from condor_daily_loss_limit_pct × pool ÷ qty. It's a HIGHER threshold
    than the 1.5× stop, so it only fires when a fast gap jumped the loss past the
    stop between sweeps — the backstop that guarantees no single day exceeds the
    daily % cap. All three exits close marketably (see _process_one_condor_exit)."""
    if force:
        return True, "force_close_15:50"
    if profit_target_debit is not None and exit_debit <= profit_target_debit:
        s = get_settings()
        if s.condor_profit_target_usd > 0:
            return True, f"profit_target_${int(s.condor_profit_target_usd)}"
        return True, f"profit_target_{int(s.condor_profit_target_pct * 100)}pct"
    loss_per_ct = exit_debit - credit_received
    if daily_loss_cap_per_contract is not None and loss_per_ct >= daily_loss_cap_per_contract:
        return True, "daily_loss_cap"
    if stop_breached(float(credit_received), float(exit_debit)):
        return True, f"stop_loss_{STOP_MULT:g}x"
    return False, ""


def _format_exit_signal(trade: Trade, exit_debit: Decimal, reason: str) -> str:
    """Broker-ready exit instructions for #signals."""
    extra = trade.extra or {}
    qty = trade.qty
    legs = {
        "short_put": extra.get("short_put", "?"),
        "long_put": extra.get("long_put", "?"),
        "short_call": extra.get("short_call", "?"),
        "long_call": extra.get("long_call", "?"),
    }

    def _strike(occ: str) -> str:
        # Last 8 chars / 1000 = strike. e.g. 00495000 → 495
        if len(occ) < 8 or not occ[-8:].isdigit():
            return "?"
        return str(Decimal(occ[-8:]) / Decimal("1000"))

    credit = trade.entry_price
    realized_per_contract = (Decimal(str(credit)) - exit_debit).quantize(Decimal("0.01"))
    qty_text = f"{qty}× " if qty != 1 else ""

    # Plain-language reason mapping.
    reason_text = {
        "stop_loss_1.5x": "🛑 stop loss (1.5× credit) — cap the loss now",
        "daily_loss_cap": "🛑 daily loss cap hit — hard floor, close now",
        "force_close_15:50": "⏰ closing before market close",
        "force_close": "⏰ closing before market close",
    }.get(reason, (
        # the profit-target reason carries its percentage (profit_target_50pct)
        "✅ profit target hit — take the gain and go flat"
        if (reason or "").startswith(("profit_target", "profit_trail"))
        else f"closing ({reason})"
    ))

    pnl_word = "profit" if realized_per_contract >= 0 else "loss"
    pnl_amount = abs(realized_per_contract)

    return (
        f"🚨 **SPY EXIT now — {reason_text}** (trade #{trade.id})\n"
        f"\n"
        f"1. **Buy back** {qty_text}**SPY ${_strike(legs['short_put'])} PUT**\n"
        f"2. **Sell** {qty_text}**SPY ${_strike(legs['long_put'])} PUT**\n"
        f"3. **Buy back** {qty_text}**SPY ${_strike(legs['short_call'])} CALL**\n"
        f"4. **Sell** {qty_text}**SPY ${_strike(legs['long_call'])} CALL**\n"
        f"\n"
        f"You'll pay about **${exit_debit}** to close. "
        f"Expected {pnl_word}: **${pnl_amount}**."
    )


def _format_exit_telemetry(trade: Trade, *, exit_debit: Decimal, reason: str) -> str:
    """Automated-exit telemetry for #trades."""
    credit = Decimal(str(trade.entry_price))
    qty = Decimal(str(trade.qty))
    pnl_per_contract = (credit - exit_debit).quantize(Decimal("0.01"))
    pnl_total = (pnl_per_contract * qty).quantize(Decimal("0.01"))
    return (
        f"🤖 **Iron-condor closed** — trade #{trade.id}\n"
        f"Reason: `{reason}` · entry credit: ${credit}/contract · "
        f"exit debit: ${exit_debit}/contract\n"
        f"Realized P&L: ${pnl_per_contract}/contract · qty {qty} · total ${pnl_total}"
    )


def _close_trade_row(
    session: Session,
    trade: Trade,
    *,
    exit_debit_per_contract: Decimal,
    order: OrderResult,
    reason: str,
) -> None:
    qty = Decimal(trade.qty)
    credit_per_contract = Decimal(str(trade.entry_price))
    pnl_per_contract = credit_per_contract - exit_debit_per_contract
    trade.exit_price = exit_debit_per_contract
    trade.realized_pnl_usd = pnl_per_contract * qty
    trade.closed_at = datetime.now(UTC)
    extra = dict(trade.extra or {})
    extra["exit_reason"] = reason
    extra["close_order_id"] = order.order_id
    extra["close_status"] = order.status
    extra["close_filled_avg_price_per_share"] = (
        str(order.filled_avg_price) if order.filled_avg_price else None
    )
    trade.extra = extra
    session.commit()


# ----------------- public API -----------------


async def run_exit_monitor(
    *,
    now: datetime | None = None,
    session_factory: Callable[[], Session] | None = None,
    chain_fetcher: Callable[..., object] = alpaca_client.get_options_chain,
    submitter: Callable[..., object] = alpaca_client.submit_iron_condor_close,
    waiter: Callable[..., object] = alpaca_client.wait_for_order,
    canceller: Callable[..., object] = alpaca_client.cancel_order,
    stock_fetcher: Callable[..., object] = alpaca_client.get_latest_stock_quote,
    position_fetcher: Callable[..., object] = alpaca_client.get_positions,
    position_closer: Callable[..., object] = alpaca_client.close_position,
    single_leg_closer: Callable[..., object] = alpaca_client.submit_single_option_buy_to_close,
    long_seller: Callable[..., object] = alpaca_client.submit_single_option_sell,
    bars_fetcher: Callable[..., object] = alpaca_client.get_recent_bars,
    force_close: bool | None = None,
    fill_timeout_s: float = 60.0,
) -> list[dict]:
    """Sweep every open iron-condor trade. Returns one dict per trade processed.

    `force_close` defaults to True once ET clock-time reaches the day's
    force_close_after() (15:45, or 12:45 on a 13:00 half day), overriding PT/stop
    logic so we never hold into the close.
    """
    now = now or datetime.now(UTC)
    factory = session_factory or make_session_factory()

    if force_close is None:
        et = to_et(now)
        force_close = et.time() >= force_close_after(et.date())

    results: list[dict] = []

    with factory() as session:
        trades = _open_iron_condor_trades(session)

    if not trades:
        return results

    for trade in trades:
        try:
            result = await _process_one_condor_exit(
                trade,
                now=now,
                factory=factory,
                chain_fetcher=chain_fetcher,
                submitter=submitter,
                waiter=waiter,
                canceller=canceller,
                stock_fetcher=stock_fetcher,
                single_leg_closer=single_leg_closer,
                long_seller=long_seller,
                bars_fetcher=bars_fetcher,
                force_close=force_close,
                fill_timeout_s=fill_timeout_s,
            )
        except Exception as e:  # noqa: BLE001 — one stuck trade must not abort the sweep
            result = await _handle_condor_exit_error(
                trade, e, canceller=canceller,
                position_fetcher=position_fetcher, position_closer=position_closer,
            )
        results.append(result)

    return results


class ExitQuoteFetchError(Exception):
    """The per-trade option-chain fetch failed BEFORE any close was decided or sent
    (e.g. a data.alpaca.markets ReadTimeout). Raised so the error handler can say
    "check skipped, nothing sent" instead of the misleading "close failed"."""


def _parse_broker_error(err: object) -> tuple[str | None, list[str], dict]:
    """Best-effort extraction of (code, related_order_ids, full_data) from an Alpaca APIError.

    Alpaca embeds a JSON object in the exception text, e.g.
    `{"available":"0","code":40310000,"held_for_orders":"0","existing_qty":"1",
    ...,"related_orders":["<id>"]}`. Returns (None, [], {}) when nothing
    parseable is found. The full `data` dict lets callers distinguish a
    genuinely held quantity (`held_for_orders` > 0) from a position shortfall
    (`held_for_orders` == 0 and `available` < requested) — two situations
    Alpaca reports under the same 40310000 code but which need opposite handling."""
    s = str(err)
    brace = s.find("{")
    if brace == -1:
        return None, [], {}
    try:
        data = json.loads(s[brace:])
    except (ValueError, json.JSONDecodeError):
        return None, [], {}
    if not isinstance(data, dict):
        return None, [], {}
    code = data.get("code")
    related = data.get("related_orders")
    related_ids = [str(o) for o in related] if isinstance(related, list) else []
    return (str(code) if code is not None else None), related_ids, data


async def _flatten_available_legs(
    trade, position_fetcher: Callable[..., object] | None,
    position_closer: Callable[..., object] | None,
) -> list[str]:
    """Close each condor leg the broker STILL holds after a combo-order shortfall
    rejection (the worthless side + wings), so nothing lingers into assignment.
    Best-effort and P&L-neutral (closeable legs are near-worthless). Returns the OCC
    symbols actually flattened."""
    if position_fetcher is None or position_closer is None:
        return []
    extra = trade.extra or {}
    legs = [extra.get(k) for k in ("short_put", "long_put", "short_call", "long_call")]
    legs = [occ for occ in legs if occ]
    try:
        positions = await position_fetcher()
    except Exception as e:  # noqa: BLE001 — a fetch blip must not abort error handling
        log.warning("exit_monitor_leg_flatten_fetch_failed", trade_id=trade.id, error=str(e))
        return []
    held: dict[str, int] = {}
    for p in positions:
        sym = getattr(p, "symbol", None)
        try:
            qty = int(Decimal(str(getattr(p, "qty", 0) or 0)))
        except (TypeError, ValueError):
            qty = 0
        if sym and qty != 0:
            held[sym] = qty
    flattened: list[str] = []
    for occ in legs:
        if occ in held:
            try:
                await position_closer(occ)
                flattened.append(occ)
                log.info(
                    "exit_monitor_leg_flattened",
                    trade_id=trade.id, symbol=occ, qty=held[occ],
                )
            except Exception as e:  # noqa: BLE001 — one leg failing must not block the rest
                log.warning(
                    "exit_monitor_leg_flatten_failed",
                    trade_id=trade.id, symbol=occ, error=str(e),
                )
    return flattened


async def _handle_condor_exit_error(
    trade, err: Exception, *, canceller: Callable[..., object],
    position_fetcher: Callable[..., object] | None = None,
    position_closer: Callable[..., object] | None = None,
) -> dict:
    """Turn a broker exception into an isolated, retry-safe result dict.

    Alpaca reports several distinct 0DTE-close failures, and the journal on live
    trades #124/#125/#126 (2026-07-20..22) showed they need different handling —
    the previous code lumped them together and misreported all of them:

    * **Held qty** (40310000, `held_for_orders` > 0 / `related_orders` present):
      a stale resting close order holds the legs. Cancel it so the next sweep can
      resubmit (cancel-replace). This is the only case where cancelling helps.
    * **Position shortfall** (40310000, `held_for_orders` == 0, `available` <
      requested): the broker position has fewer contracts than the trade row's
      qty (partial fill / leg desync upstream). Nothing is held — cancelling does
      nothing. #124 hit this and was mislabeled "held by a resting order
      (cancelled: none found)". Report it accurately; the reconciler settles the
      remainder at expiry.
    * **Intent mismatch** (42210000): the broker won't accept `buy_to_close`
      because it no longer sees the short leg as open at expiry (#125). Expected
      0DTE endgame — the reconciler settles it. Surface calmly, don't cancel.

    All three fall through to reconciler settlement, so realized P&L is unaffected;
    the goal here is accurate, low-noise reporting and cancelling only when it
    actually unblocks a resubmit.

    * **Quote fetch failed** (ExitQuoteFetchError): the chain read timed out before
      any decision — no order exists. 2026-10-29 #201 posted "close failed" for a
      data ReadTimeout on a healthy, inside condor. Say what actually happened."""
    if isinstance(err, ExitQuoteFetchError):
        log.warning(
            "exit_monitor_quote_fetch_failed",
            trade_id=trade.id, error=str(err),
        )
        return {
            "trade_id": trade.id,
            "status": "quote_fetch_failed",
            "error_sig": f"{trade.id}:quote_fetch",
            "error_text": (
                f"ℹ️ Iron-condor #{trade.id} exit check skipped — option quotes didn't "
                f"load (`{err}`). No close was attempted; position unchanged. Retrying "
                "next sweep (stop/target can't act until quotes return)."
            ),
        }

    err_str = str(err)
    code, related, data = _parse_broker_error(err)

    def _as_int(key: str) -> int | None:
        try:
            return int(str(data.get(key)))
        except (TypeError, ValueError):
            return None

    held_for_orders = _as_int("held_for_orders")
    available = _as_int("available")
    requested = _as_int("qty") or (int(trade.qty) if trade.qty is not None else None)

    is_qty_err = (
        code == "40310000"
        or "insufficient qty" in err_str
        or "held_for_orders" in err_str
    )
    # A quantity IS actually held only when the broker says so (held_for_orders>0)
    # or hands us related order IDs to cancel. held_for_orders==0 with a short
    # `available` is a position shortfall, not a held order — cancelling is a no-op.
    qty_held = is_qty_err and (bool(related) or (held_for_orders or 0) > 0)

    if qty_held:
        for oid in related:
            try:
                await canceller(oid)
                log.warning(
                    "exit_monitor_cancelled_stale_order",
                    trade_id=trade.id, order_id=oid,
                )
            except Exception as ce:  # noqa: BLE001 — cancel is best-effort
                log.warning(
                    "exit_monitor_cancel_failed",
                    trade_id=trade.id, order_id=oid, error=str(ce),
                )
        log.error(
            "exit_monitor_trade_failed",
            trade_id=trade.id, error=err_str,
            error_type=type(err).__name__, cancelled=list(related),
        )
        cancelled = ", ".join(related) if related else "none found"
        return {
            "trade_id": trade.id,
            "status": "submit_error_qty_held",
            "error_sig": f"{trade.id}:qty_held",
            "error_text": (
                f"⚠️ Iron-condor close for trade #{trade.id} blocked — its quantity is "
                f"held by a resting order (cancelled: {cancelled}). Will retry next sweep."
            ),
        }

    # Position shortfall — the broker has fewer contracts than we expect (a leg was
    # pre-processed/exercised at expiry, so the combo order was rejected as a whole).
    # Nothing to cancel. LEG-LEVEL FALLBACK: the OTHER legs (the worthless side +
    # wings) are usually still fully held — flatten whatever IS still open so nothing
    # lingers into assignment/residue. The reconciler settles the exercised remainder;
    # the flattened legs are near-worthless so realized P&L is unaffected.
    if is_qty_err:
        log.warning(
            "exit_monitor_position_shortfall",
            trade_id=trade.id, available=available, requested=requested,
            held_for_orders=held_for_orders, error=err_str,
        )
        flattened = await _flatten_available_legs(trade, position_fetcher, position_closer)
        flat_note = f" Flattened still-open legs: {', '.join(flattened)}." if flattened else ""
        return {
            "trade_id": trade.id,
            "status": "submit_error_qty_short",
            "error_sig": f"{trade.id}:qty_short",
            "flattened_legs": flattened,
            "error_text": (
                f"ℹ️ Iron-condor #{trade.id} — broker position "
                f"({available if available is not None else '?'}) is short of expected "
                f"({requested if requested is not None else '?'}); nothing held to cancel."
                f"{flat_note} Reconciler will settle the remainder at expiry."
            ),
        }

    # Intent mismatch at expiry (42210000) — the broker no longer treats the short
    # leg as closeable. Expected 0DTE endgame; reconciler settles. Calm message.
    if code == "42210000" or "position intent mismatch" in err_str:
        log.warning(
            "exit_monitor_intent_mismatch",
            trade_id=trade.id, error=err_str,
        )
        return {
            "trade_id": trade.id,
            "status": "submit_error_intent_mismatch",
            "error_sig": f"{trade.id}:intent_mismatch",
            "error_text": (
                f"ℹ️ Iron-condor #{trade.id} — broker rejected intraday close at expiry "
                "(position intent mismatch). Reconciler will settle at expiry."
            ),
        }

    log.error(
        "exit_monitor_trade_failed",
        trade_id=trade.id, error=err_str, error_type=type(err).__name__,
    )
    return {
        "trade_id": trade.id,
        "status": "submit_error",
        "error_sig": f"{trade.id}:{code or type(err).__name__}",
        "error_text": (
            f"⚠️ Iron-condor close failed for trade #{trade.id}: "
            f"`{type(err).__name__}: {err}`"
        ),
    }


async def _process_one_condor_exit(
    trade,
    *,
    now: datetime,
    factory: Callable[[], Session],
    chain_fetcher: Callable[..., object],
    submitter: Callable[..., object],
    waiter: Callable[..., object],
    canceller: Callable[..., object],
    stock_fetcher: Callable[..., object],
    single_leg_closer: Callable[..., object] = alpaca_client.submit_single_option_buy_to_close,
    long_seller: Callable[..., object] = alpaca_client.submit_single_option_sell,
    bars_fetcher: Callable[..., object] = alpaca_client.get_recent_bars,
    force_close: bool,
    fill_timeout_s: float,
) -> dict:
    """Evaluate one open iron-condor trade and close it if a threshold fired.

    Returns exactly one result dict. Raises only on unexpected broker/IO errors;
    the caller isolates those (see `_handle_condor_exit_error`) so a single stuck
    trade cannot abort the whole sweep."""
    extra = trade.extra or {}
    legs = (
        extra.get("short_put"),
        extra.get("long_put"),
        extra.get("short_call"),
        extra.get("long_call"),
    )
    if not all(legs):
        log.warning("exit_monitor_missing_legs", trade_id=trade.id, extra=extra)
        return {"trade_id": trade.id, "status": "missing_legs"}

    # Idempotency: once the assignment config has legged out this trade, its short(s)
    # are already flat and it's waiting on the 16:03 reconciler for the residual. Do NOT
    # re-process it on later force-close passes — that re-fired the leg-out and attempted
    # a stale 4-leg close (intent_mismatch), and clobbered the assignment_legs_closed
    # record so the reconciler mis-booked full credit (2026-09-14 first live firing).
    if extra.get("assignment_legs_closed"):
        return {"trade_id": trade.id, "status": "assignment_closed_already"}

    try:
        chain = await chain_fetcher(
            "SPY", expiry=trade.opened_at.date()
            if trade.opened_at is not None
            else now.date(),
        )
    except Exception as e:  # noqa: BLE001 — re-raised typed; nothing has been sent yet
        raise ExitQuoteFetchError(f"{type(e).__name__}: {e}") from e
    exit_debit = _compute_exit_debit_per_contract(
        chain=chain,
        short_put_occ=legs[0],
        long_put_occ=legs[1],
        short_call_occ=legs[2],
        long_call_occ=legs[3],
    )
    if exit_debit is None:
        log.warning("exit_monitor_no_quotes", trade_id=trade.id)
        return {"trade_id": trade.id, "status": "no_quotes"}

    credit = Decimal(str(trade.entry_price))
    # Option B — hard daily loss cap: a per-contract loss ceiling from
    # condor_daily_loss_limit_pct × pool ÷ qty. When enabled, no single day can
    # exceed that % of the pool (the 1.5× stop normally cuts first at a smaller
    # loss; this catches a fast gap that jumped past the stop between sweeps).
    settings = get_settings()
    daily_cap_per_ct: Decimal | None = None
    if settings.condor_daily_loss_limit_pct > 0 and trade.qty:
        cap_total = settings.trading_capital_usd * settings.condor_daily_loss_limit_pct
        daily_cap_per_ct = (cap_total / Decimal(str(trade.qty))).quantize(Decimal("0.01"))
    # PROFIT TARGET / TRAILING LOCK (opt-in, all off by default). Gated on the
    # session's opening range — see condor_profit_target_on_quiet for which side
    # of the threshold and why.
    pt_debit: Decimal | None = None
    trail_reason: str | None = None
    pt_enabled = (settings.condor_profit_target_pct > 0
                  or settings.condor_profit_target_usd > 0
                  or settings.condor_profit_trail_usd > 0)
    if pt_enabled and not force_close:
        rng = await _opening_range_pct(trade, bars_fetcher, factory)
        if _profit_target_applies(rng):
            pt_debit = _profit_target_debit(credit, trade.qty)
            # TRAILING lock: ratchet a floor up as profit climbs and exit on a
            # retreat back to it. Evaluated here rather than inside the pure
            # _decide_exit because it needs dollar profit and persisted state.
            if settings.condor_profit_trail_usd > 0 and trade.qty:
                profit = (credit - exit_debit) * Decimal(str(trade.qty))
                cap = settings.condor_profit_trail_cap_usd
                if cap > 0 and profit >= cap:
                    trail_reason = f"profit_trail_cap_${int(cap)}"
                else:
                    floor = _trail_floor(trade, profit, factory)
                    if floor is not None and profit <= floor:
                        trail_reason = f"profit_trail_${int(floor)}"
        else:
            log.info(
                "exit_monitor_profit_target_not_in_scope",
                trade_id=trade.id, opening_range_pct=rng,
                threshold=settings.condor_profit_target_open_range_pct,
                on_quiet=settings.condor_profit_target_on_quiet,
            )

    if trail_reason is not None:
        log.info("exit_monitor_trail_exit", trade_id=trade.id,
                 reason=trail_reason, exit_debit=str(exit_debit))
        should_exit, reason = True, trail_reason
    else:
        should_exit, reason = _decide_exit(
            credit_received=credit,
            exit_debit=exit_debit,
            force=force_close,
            daily_loss_cap_per_contract=daily_cap_per_ct,
            profit_target_debit=pt_debit,
        )
    if not should_exit:
        # The de-bounce must restart when the stop condition lapses, and a debit back
        # under the trigger IS a lapse. _stop_persist_ok's reset only ran on the
        # stop-loss branch below, so a recovery that dropped the debit under the
        # trigger never cleared stop_armed_since: a later re-breach fired at once
        # on the first touch's clock (#208, 2026-11-16: held_seconds=4185).
        _stop_persist_ok(trade, now, False, factory)
        return {
            "trade_id": trade.id,
            "status": "hold",
            "credit": str(credit),
            "exit_debit": str(exit_debit),
        }

    # Distance-aware stop (opt-in): the 1.5× stop triggers on the mark-to-market loss
    # alone, so on thin-credit days it fires on the OTM APPROACH — while SPY is still
    # short of a short strike — then SPY reverts and it would have expired for full
    # credit (a whipsaw). When enabled, SUPPRESS the stop (hold) unless SPY is within
    # condor_stop_arm_band_pct of a short strike (or through it) — only cut on a real
    # breach. Only stop_loss reasons are gated: daily_loss_cap is the fast-gap backstop
    # and force_close has its own near-strike logic below. FAIL-SAFE: unknown spot →
    # _near_short_strike True → the stop still fires (we don't gamble on a blind quote).
    #
    # TIME-SCALED variant (condor_stop_arm_through_pct_*, both 0 = off): instead of
    # arming at the touch, require SPY to be measurably THROUGH the strike, deeper
    # early in the session than late. The stop otherwise fires at peak time value —
    # $1,786/stop measured — which is premium that decays for free if held.
    if settings.condor_distance_aware_stop and reason.startswith("stop_loss"):
        spot = await _fetch_spot(stock_fetcher, trade.id)
        depth = _stop_arm_depth(now)
        armed = (
            _through_short_strike(spot, legs[0], legs[2], depth) if depth > 0
            else _near_short_strike(spot, legs[0], legs[2],
                                    settings.condor_stop_arm_band_pct)
        )
        # DE-BOUNCE: a real breach stays through the strike; a whipsaw pops back.
        # Require the armed condition to hold continuously before cutting.
        if not _stop_persist_ok(trade, now, armed, factory):
            log.info(
                "exit_monitor_stop_suppressed_inside", trade_id=trade.id,
                spot=str(spot), short_put=legs[0], short_call=legs[2],
                reason=reason, exit_debit=str(exit_debit),
                arm_depth_pct=f"{depth:.5f}", armed=armed,
                persist_seconds=settings.condor_stop_persist_seconds,
            )
            return {
                "trade_id": trade.id,
                "status": "stop_suppressed_inside",
                "reason": reason,
                "credit": str(credit),
                "exit_debit": str(exit_debit),
            }

    # Smart force-close: the time-based deadline pays the 4-leg exit spread on EVERY
    # open condor. On a position comfortably inside its short strikes — which would
    # expire worthless for free — that spread is pure drag. So when the ONLY reason
    # to exit is the deadline (not a loss-cut), skip the close and let it expire
    # unless SPY is near a short strike (pin/breach risk). Stop / daily-cap exits
    # always close (they mean the position is already losing).
    if reason.startswith("force_close"):
        spot = await _fetch_spot(stock_fetcher, trade.id)
        if not _near_short_strike(spot, legs[0], legs[2]):
            log.info(
                "exit_monitor_expire_inside", trade_id=trade.id,
                spot=str(spot), short_put=legs[0], short_call=legs[2],
            )
            return {
                "trade_id": trade.id,
                "status": "expire_inside",
                "reason": reason,
                "exit_debit": str(exit_debit),
            }
        # Near a short strike at the deadline. ASSIGNMENT CONFIG (opt-in, SPY-only):
        # instead of the blunt 4-leg close, buy back ONLY the at-risk short leg(s)
        # (single-leg, marketable) and let the longs + OTM short expire — cheaper, and
        # it's the short that carries assignment risk. NOTE (pre-deploy): the residual
        # (longs + untouched OTM short) is left to the 16:03 reconciler to settle;
        # verify the reconciler prices a partially-closed condor correctly before
        # enabling. XSP condors never reach here with the flag on (cash-settled).
        if settings.condor_assignment_close:
            return await _assignment_leg_out(
                trade, spot=spot, legs=legs, chain=chain,
                closer=single_leg_closer, waiter=waiter,
                buf=settings.condor_assign_close_buffer_pct,
                fill_timeout_s=fill_timeout_s, factory=factory, reason=reason,
            )

    # PROFIT-TARGET exits close SELECTIVELY (opt-in, default on): buy back only the
    # short(s) actually near the money and let the far short + both longs expire
    # free. The far short is nearly worthless, so closing it is pure spread cost —
    # measured on #189 (10-12), closing BOTH shorts cost $5/ct where the near leg
    # alone was $3/ct, turning a +$644 baseline into +$588.
    #
    # If NEITHER short is near the money the position is in no danger and will
    # expire for MORE than the target, so holding beats banking: return without
    # closing anything. The target simply re-evaluates on the next sweep.
    #
    # ⚠️ This leaves the far short spread open until expiry. Harmless when the
    # target fires late (both firings so far were 15:40), but a target that fires
    # early leaves that leg exposed for hours. Set
    # CONDOR_PROFIT_TARGET_SELECTIVE=false to close both shorts instead.
    if (settings.condor_profit_target_selective
            and reason.startswith(("profit_target", "profit_trail"))):
        spot = await _fetch_spot(stock_fetcher, trade.id)
        if not _near_short_strike(
            spot, legs[0], legs[2], settings.condor_assign_close_buffer_pct
        ):
            log.info(
                "exit_monitor_target_expire_inside", trade_id=trade.id,
                spot=str(spot), reason=reason, exit_debit=str(exit_debit),
            )
            return {
                "trade_id": trade.id,
                "status": "expire_inside",
                "reason": reason,
                "exit_debit": str(exit_debit),
            }
        log.info(
            "exit_monitor_profit_target_close", trade_id=trade.id, reason=reason,
            exit_debit=str(exit_debit), spot=str(spot), selective=True,
        )
        return await _assignment_leg_out(
            trade, spot=spot, legs=legs, chain=chain,
            closer=single_leg_closer, waiter=waiter,
            buf=settings.condor_assign_close_buffer_pct,
            fill_timeout_s=fill_timeout_s, factory=factory, reason=reason,
        )

    # SINGLE-LEG FIRST (primary path for loss-cuts). The 4-leg MLEG combo won't fill on
    # illiquid/fast books (the 2026-09-16 FOMC breach → −$6k). So for stop_loss /
    # daily_loss_cap / force_close that reach here, buy back BOTH shorts single-leg
    # directly — each hits its own deep book and fills reliably, with no MLEG attempt
    # and no fill-timeout latency. Longs expire; the reconciler prices the residual off
    # the fills. Doesn't need a spot quote (close_all flattens both regardless). The
    # assignment config's selective near-strike leg-out already returned above.
    if settings.condor_stop_single_leg:
        log.info("exit_monitor_single_leg_close", trade_id=trade.id, reason=reason)
        spot = await _fetch_spot(stock_fetcher, trade.id)
        # _assignment_leg_out now carries `reason` in its result for every caller.
        # On a LOSS-CUT also sell the paired long — the stop fires with SPY at/through
        # the short, so the long still has premium ($186/stop measured). Passing the
        # seller ONLY here keeps the 15:45 assignment leg-out unchanged, where the
        # longs really are worthless and selling them would pay spread for nothing.
        return await _assignment_leg_out(
            trade, spot=spot, legs=legs, chain=chain,
            closer=single_leg_closer, waiter=waiter,
            buf=settings.condor_assign_close_buffer_pct,
            fill_timeout_s=fill_timeout_s, factory=factory, close_all=True,
            reason=reason,
            long_seller=long_seller if settings.condor_sell_longs_on_stop else None,
        )

    # Option A (legacy, flag off) — EVERY condor exit closes marketably. All condor
    # exits are loss-cuts or the time-based force-close (there's no profit target), so a
    # fair-value limit that rests unfilled just lets the loss ride to full defined
    # risk (the recurring MLEG close-failure). Submit a cap-marketable limit at the
    # wing width — the intrinsic max cost to close a defined-risk spread — so the
    # order always crosses while never paying more than the max loss we already
    # accepted. The actual fill (final.filled_avg_price) still drives realized P&L.
    # (Previously only force_close_15:50 was marketable, which is why the 1.5× stop
    # so often failed to actually cap the loss.)
    wing = Decimal(str(extra.get("wing_width") or "5"))
    submit_debit = max(exit_debit, (wing * Decimal("100")).quantize(Decimal("0.01")))

    order = await submitter(
        qty=int(Decimal(str(trade.qty))),
        limit_debit_per_contract=submit_debit,
        short_put=legs[0],
        long_put=legs[1],
        short_call=legs[2],
        long_call=legs[3],
    )
    final = await waiter(order.order_id, timeout_s=fill_timeout_s)
    log.info(
        "exit_monitor_close_terminal",
        trade_id=trade.id,
        reason=reason,
        order_id=final.order_id,
        status=final.status,
    )

    actual_debit = exit_debit
    if final.filled_avg_price is not None:
        # Closing an IC is a net DEBIT (buying back the spread). Alpaca returns a
        # positive per-share price for debit fills; take abs as a safety net in
        # case the sign convention varies.
        actual_debit = abs(final.filled_avg_price * Decimal("100")).quantize(
            Decimal("0.01")
        )

    if final.status == "filled":
        with factory() as session:
            row = session.get(Trade, trade.id)
            if row is not None:
                _close_trade_row(
                    session,
                    row,
                    exit_debit_per_contract=actual_debit,
                    order=final,
                    reason=reason,
                )
        signal_text = _format_exit_signal(trade, exit_debit, reason)
        trade_text = _format_exit_telemetry(
            trade, exit_debit=actual_debit, reason=reason
        )
        return {
            "trade_id": trade.id,
            "status": "closed",
            "reason": reason,
            "exit_debit": str(actual_debit),
            "realized_pnl_per_contract": str(credit - actual_debit),
            "signal_text": signal_text,
            "trade_text": trade_text,
        }

    # Submitted but did NOT fill — either a terminal non-filled status
    # (canceled/rejected) or a still-live `new`/`accepted` after the wait timed out.
    # A live unfilled order keeps holding the legs' quantity, so the NEXT sweep's
    # resubmit hits `insufficient qty` (this is exactly how #126, 2026-07-22, left a
    # `new` order resting until the DAY TIF expired it at 16:00). Cancel it here so
    # the position is clean for the reconciler / next attempt. Best-effort: a cancel
    # that fails (already terminal) is harmless.
    if final.status not in _DEAD_ORDER_STATUSES:
        try:
            await canceller(final.order_id)
            log.warning(
                "exit_monitor_cancelled_unfilled_close",
                trade_id=trade.id, order_id=final.order_id, status=final.status,
            )
        except Exception as ce:  # noqa: BLE001 — cancel is best-effort
            log.warning(
                "exit_monitor_cancel_unfilled_failed",
                trade_id=trade.id, order_id=final.order_id, error=str(ce),
            )

    # SINGLE-LEG FALLBACK (unconditional): the legacy MLEG close just failed to fill,
    # so rather than let the loss ride to full defined risk (the 2026-09-16 FOMC breach
    # → −$6k), always buy back BOTH shorts single-leg — each hits its own deep book and
    # fills reliably; longs expire and the reconciler prices the residual off the fills.
    # (With condor_stop_single_leg on we never reach here — single-leg is the primary
    # path above. This backstops the legacy MLEG path.)
    log.warning("exit_monitor_stop_single_leg_fallback", trade_id=trade.id, reason=reason)
    spot = await _fetch_spot(stock_fetcher, trade.id)
    return await _assignment_leg_out(
        trade, spot=spot, legs=legs, chain=chain,
        closer=single_leg_closer, waiter=waiter,
        buf=settings.condor_assign_close_buffer_pct,
        fill_timeout_s=fill_timeout_s, factory=factory, close_all=True,
        reason=reason,
    )
