"""Position reconciliation on daemon startup.

Compares Alpaca's live option positions against the DB's open Trade rows
and repairs any mismatch caused by a crash, restart, or ghost fill.

Two cases:
  1. DB open, Alpaca gone  → position was closed/expired outside the bot
     (manual close, expiry, broker action). Mark the DB row closed at the
     last known bid so the capital model is accurate.
  2. Alpaca open, DB missing → position was opened outside the bot or the
     DB write failed after a fill. Log a warning — we can't safely reconstruct
     entry price or strategy metadata, so the operator must handle manually.

Runs once at startup before the scheduler starts. Silent if everything matches.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy import select

from integrations import alpaca_client
from trademaster.db import Trade, make_session_factory
from trademaster.logging import get_logger
from trademaster.timeutils import ET, to_et

log = get_logger(__name__)

_DIRECTIONAL_STRATEGIES = {"directional_call", "directional_put"}
# Long single-leg options booked one row per position (directional + stock options).
_LONG_OPTION_STRATEGIES = _DIRECTIONAL_STRATEGIES | {"stock_opt_call", "stock_opt_put"}
_CONDOR_STRATEGIES = {"spy_0dte_ic"}


def _strike_from_occ(occ: str) -> Decimal:
    """OCC strike = the trailing 8 digits scaled by 1/1000 (…00732000 → 732.000)."""
    return Decimal(occ[-8:]) / 1000


def _condor_settlement_debit(
    spot: float,
    *,
    short_put: Decimal,
    long_put: Decimal,
    short_call: Decimal,
    long_call: Decimal,
    max_loss_per_contract: Decimal | None,
) -> Decimal:
    """Per-contract dollar debit to settle an expired iron condor at intrinsic value.

    Standard condor payoff — only one side can finish ITM. Each spread's loss is
    bounded by its wing width, and the whole thing is capped at the trade's
    recorded max loss. Returns $/contract (per-share intrinsic × 100), matching
    the credit unit in `entry_price`. A fully-worthless expiry (spot between the
    shorts) returns 0 → full credit kept.
    """
    put_side = max(0.0, float(short_put) - spot) - max(0.0, float(long_put) - spot)
    call_side = max(0.0, spot - float(short_call)) - max(0.0, spot - float(long_call))
    intrinsic_per_share = max(0.0, put_side) + max(0.0, call_side)
    debit = Decimal(str(round(intrinsic_per_share * 100, 2)))
    if max_loss_per_contract is not None and debit > max_loss_per_contract:
        debit = max_loss_per_contract
    return debit


def _condor_settlement_debit_legout(
    spot: float,
    *,
    short_put: Decimal,
    long_put: Decimal,
    short_call: Decimal,
    long_call: Decimal,
    closed_put_fill: Decimal | None,
    closed_call_fill: Decimal | None,
    max_loss_per_contract: Decimal | None,
    sold_put_fill: Decimal | None = None,
    sold_call_fill: Decimal | None = None,
) -> Decimal:
    """Settlement debit for a condor whose short leg(s) were bought back by the
    assignment config's 15:50 leg-out. For a CLOSED short, the cost is the actual
    buyback price we paid (not intrinsic). A non-closed side settles at normal spread
    intrinsic. A closed side CAN net a credit (naked long finishes ITM) — so it is
    NOT floored at 0, unlike a held spread. Result is $/contract to match entry_price.

    The same-side LONG is credited one of two ways, and getting this wrong
    double-counts it:
      * `sold_*_fill` given — the loss-cut also SOLD the long, so credit the ACTUAL
        sale proceeds. The leg is gone; it cannot also pay expiry intrinsic.
      * otherwise — the long is still held, so credit its expiry intrinsic.
    """
    sp, lp, sc, lc = float(short_put), float(long_put), float(short_call), float(long_call)
    if closed_put_fill is not None:
        long_put_credit = (float(sold_put_fill) if sold_put_fill is not None
                           else max(0.0, lp - spot))
        put_cost = float(closed_put_fill) - long_put_credit
    else:
        put_cost = max(0.0, max(0.0, sp - spot) - max(0.0, lp - spot))
    if closed_call_fill is not None:
        long_call_credit = (float(sold_call_fill) if sold_call_fill is not None
                            else max(0.0, spot - lc))
        call_cost = float(closed_call_fill) - long_call_credit
    else:
        call_cost = max(0.0, max(0.0, spot - sc) - max(0.0, spot - lc))
    debit = Decimal(str(round((put_cost + call_cost) * 100, 2)))
    if max_loss_per_contract is not None and debit > max_loss_per_contract:
        debit = max_loss_per_contract
    return debit


async def _underlying_close_on(d: date, symbol: str = "SPY") -> float | None:
    """Settlement close for the underlying on expiry date `d` (ET session)."""
    try:
        bars = await alpaca_client.get_daily_bars(symbol, limit=10)
    except Exception as e:  # noqa: BLE001
        log.warning("reconciler_settlement_bars_failed", symbol=symbol, error=str(e))
        return None
    for b in bars:
        if to_et(b.timestamp).date() == d:
            return float(b.close)
    return None


# Options settle at the 16:00 ET close. A same-day settlement run must not fire
# before then (the 0DTE is still live intraday).
_SETTLEMENT_TIME_ET = time(16, 0)


async def _settlement_close_on(expiry: date, *, now: datetime) -> float | None:
    """Underlying settlement close for `expiry`.

    Right after the bell the DAILY bar isn't published yet, so prefer the last
    intraday 5-min close when it lands on the expiry date (≈ the 16:00 settlement).
    Fall back to the daily bar for a prior-day expiry or an evening/next-morning
    run (where today's intraday bars belong to a different date)."""
    try:
        bars = await alpaca_client.get_recent_bars("SPY", timeframe_minutes=5, limit=80)
        if bars and to_et(bars[-1].timestamp).date() == expiry:
            return float(bars[-1].close)
    except Exception as e:  # noqa: BLE001 — intraday is best-effort; daily is the fallback
        log.warning("reconciler_intraday_close_failed", expiry=str(expiry), error=str(e))
    return await _underlying_close_on(expiry)


async def settle_expired_condors(
    *,
    now: datetime | None = None,
    session_factory=None,
) -> list[str]:
    """Book intrinsic expiry settlement for every condor whose expiry has PASSED.

    'Passed' means the expiry date is before today, OR it is today and the ET clock
    is at/after the 16:00 settlement — so this settles same-day right after the bell
    as well as next-morning. The exit monitor's MLEG close often doesn't book at
    expiry (order rests / legs swept / no quotes), so without this a condor would
    sit open until the next daemon start. Deterministic intrinsic payoff from the
    underlying's expiry-day close; needs no quotes or order. Idempotent — an
    already-closed row is skipped. Returns human-readable ✅/⚠️ lines."""
    now = now or datetime.now(UTC)
    now_et = to_et(now)
    today = now_et.date()
    past_settlement = now_et.time() >= _SETTLEMENT_TIME_ET
    sf = session_factory or make_session_factory()
    warnings: list[str] = []

    with sf() as session:
        db_condors = list(session.execute(
            select(Trade).where(
                Trade.strategy.in_(_CONDOR_STRATEGIES),
                Trade.closed_at.is_(None),
            )
        ).scalars())

    for trade in db_condors:
        extra = trade.extra or {}
        legs = {k: extra.get(k) for k in ("short_put", "long_put", "short_call", "long_call")}

        expiry = trade.opened_at.date() if trade.opened_at is not None else None
        exp_str = extra.get("expiry")
        if exp_str:
            try:
                expiry = date.fromisoformat(exp_str)
            except ValueError:
                pass
        if expiry is None:
            continue
        # Not yet expired: a future/multi-day expiry, or today before the 16:00 bell.
        if expiry > today or (expiry == today and not past_settlement):
            continue

        if not all(legs.values()):
            warnings.append(
                f"⚠️ Reconciler: condor #{trade.id} expired {expiry} but is missing leg "
                f"OCCs in extra — cannot settle, left open. Handle manually."
            )
            log.warning("reconciler_condor_missing_legs", trade_id=trade.id, extra=extra)
            continue

        spot = await _settlement_close_on(expiry, now=now)
        if spot is None:
            warnings.append(
                f"⚠️ Reconciler: condor #{trade.id} expired {expiry} but no underlying "
                f"close found for that date — left open. Handle manually."
            )
            continue

        mlc = extra.get("max_loss_per_contract")
        max_loss = Decimal(str(mlc)) if mlc is not None else None
        strikes = dict(
            short_put=_strike_from_occ(legs["short_put"]),
            long_put=_strike_from_occ(legs["long_put"]),
            short_call=_strike_from_occ(legs["short_call"]),
            long_call=_strike_from_occ(legs["long_call"]),
        )
        # Assignment config: if the 15:50 leg-out bought back a short, price the residual
        # off the actual buyback fills (a closed short cost us its fill, not intrinsic; its
        # long still settles at intrinsic). A leg with a non-filled order is treated as
        # still-held → normal intrinsic (fail-safe: it may still assign, but P&L is right).
        legout = {
            c.get("side"): c.get("fill")
            for c in (extra.get("assignment_legs_closed") or [])
            if c.get("status") == "filled" and c.get("fill")
        }
        # A loss-cut may ALSO have sold the paired long. Those legs are gone, so they
        # must be credited at their actual sale proceeds rather than expiry intrinsic.
        sold = {
            c.get("side"): c.get("fill")
            for c in (extra.get("long_legs_sold") or [])
            if c.get("status") == "filled" and c.get("fill")
        }
        if legout:
            debit = _condor_settlement_debit_legout(
                spot, **strikes,
                closed_put_fill=Decimal(str(legout["put"])) if "put" in legout else None,
                closed_call_fill=Decimal(str(legout["call"])) if "call" in legout else None,
                sold_put_fill=Decimal(str(sold["put"])) if "put" in sold else None,
                sold_call_fill=Decimal(str(sold["call"])) if "call" in sold else None,
                max_loss_per_contract=max_loss,
            )
        else:
            debit = _condor_settlement_debit(spot, **strikes, max_loss_per_contract=max_loss)

        with sf() as session:
            row = session.get(Trade, trade.id)
            if row is None or row.closed_at is not None:
                continue
            credit = Decimal(str(row.entry_price))
            qty = Decimal(str(row.qty))
            realized = (credit - debit) * qty
            row.exit_price = debit
            row.realized_pnl_usd = realized
            # Date the close to the 16:00 ET expiry, not "now", so weekly-review
            # week attribution stays correct.
            row.closed_at = datetime.combine(expiry, time(16, 0), tzinfo=ET).astimezone(UTC)
            ex = dict(row.extra or {})
            ex["exit_reason"] = "expired_settled_legout" if legout else "expired_settled"
            ex["exit_reasoning"] = (
                f"0DTE condor settled by reconciler from SPY {spot:.2f} close on "
                f"{expiry} (debit ${float(debit):.2f}/contract"
                + (f", residual after assignment-config leg-out of {sorted(legout)})."
                   if legout else "). The intraday MLEG close did not book "
                   "(legs swept / no quotes at expiry).")
            )
            ex["settlement_spot"] = round(spot, 2)
            row.extra = ex
            session.commit()

        warnings.append(
            f"✅ Reconciler: condor #{trade.id} expired {expiry}, settled at SPY "
            f"{spot:.2f} → realized ${float(realized):+.2f} (debit ${float(debit):.2f}/ct)."
        )
        log.info(
            "reconciler_condor_settled",
            trade_id=trade.id, expiry=str(expiry), spot=spot,
            debit=str(debit), realized=str(realized),
        )

    return warnings


async def liquidate_assignment_residue() -> list[str]:
    """Flatten any equity position left behind by an option assignment.

    The bot only ever holds options (directional longs + condor legs); it never
    intends to hold stock. So any *equity* position at the broker is residue from
    an ITM short leg being assigned — e.g. a condor short put finishing ITM assigns
    100 shares/contract of the underlying, which lands overnight and ties up ALL
    buying power (a 2-lot 747 put → 200 SPY ≈ $150k, cash goes negative, both
    directional AND condor orders start failing with `options_buying_power: 0`).

    Booking the condor's P&L in the DB does NOT clear this broker position, so we
    sweep it here: sell every non-option position at market and report what went.
    Idempotent — a clean account yields no orders. Runs at startup (catches the
    weekend/overnight assignment) and right after the same-day settlement job."""
    try:
        positions = await alpaca_client.get_positions()
    except Exception as e:  # noqa: BLE001
        log.warning("assignment_sweep_fetch_failed", error=str(e))
        return [f"⚠️ Reconciler: could not fetch positions for assignment sweep ({e})"]

    equity = [p for p in positions if "option" not in str(getattr(p, "asset_class", "")).lower()]
    warnings: list[str] = []
    for p in equity:
        try:
            oid = await alpaca_client.close_position(p.symbol)
            warnings.append(
                f"✅ Reconciler: flattened assignment residue — sold {p.qty} {p.symbol} "
                f"(mv ${float(p.market_value):,.0f}, upl ${float(p.unrealized_pl):+.0f}) "
                f"at market. This position was assigned from an ITM short option leg "
                f"and was tying up buying power (order {oid})."
            )
            log.warning(
                "assignment_residue_liquidated",
                symbol=p.symbol, qty=str(p.qty),
                market_value=str(p.market_value), order_id=oid,
            )
        except Exception as e:  # noqa: BLE001
            warnings.append(
                f"⚠️ Reconciler: found assignment residue {p.qty} {p.symbol} but "
                f"the close order FAILED ({e}) — buying power still tied up, flatten manually."
            )
            log.error("assignment_residue_liquidate_failed", symbol=p.symbol, error=str(e))
    return warnings


async def reconcile_positions(session_factory=None) -> list[str]:
    """Reconcile DB open trades against live Alpaca positions.

    Returns a list of human-readable warning messages (empty if clean).
    """
    sf = session_factory or make_session_factory()
    warnings: list[str] = []

    # Fetch live Alpaca option positions
    try:
        live_positions = await alpaca_client.get_positions()
    except Exception as e:  # noqa: BLE001
        log.warning("reconciler_positions_fetch_failed", error=str(e))
        return [f"⚠️ Reconciler: could not fetch Alpaca positions ({e}) — skipping check"]

    live_occs: set[str] = {
        getattr(p, "symbol", "")
        for p in live_positions
        if "option" in str(getattr(p, "asset_class", "")).lower()
    }

    # Fetch DB open directional trades
    with sf() as session:
        db_open = list(session.execute(
            select(Trade).where(
                Trade.strategy.in_(_LONG_OPTION_STRATEGIES),
                Trade.closed_at.is_(None),
            )
        ).scalars())

    db_occs: dict[str, Trade] = {
        (t.extra or {}).get("occ_symbol", t.symbol): t
        for t in db_open
    }

    # Case 1: DB open but not in Alpaca → closed outside the bot
    for occ, trade in db_occs.items():
        if occ not in live_occs:
            # Fetch last known quote for exit price approximation
            exit_price = trade.entry_price  # fallback: record at entry
            try:
                quote = await alpaca_client.get_single_option_quote(occ)
                if quote and quote.bid > 0:
                    exit_price = quote.bid
            except Exception:  # noqa: BLE001
                pass

            with sf() as session:
                row = session.get(Trade, trade.id)
                if row is not None and row.closed_at is None:
                    entry_p = Decimal(str(row.entry_price))
                    exit_p = Decimal(str(exit_price))
                    row.exit_price = exit_p
                    row.realized_pnl_usd = (exit_p - entry_p) * 100 * Decimal(str(row.qty))
                    row.closed_at = datetime.now(UTC)
                    extra = dict(row.extra or {})
                    extra["exit_reason"] = "reconciliation_not_in_broker"
                    extra["exit_reasoning"] = "Position missing from Alpaca on daemon startup — closed by reconciler"
                    row.extra = extra
                    session.commit()

            msg = (
                f"⚠️ Reconciler: trade #{trade.id} ({occ}) was open in DB but "
                f"not found in Alpaca — marked closed at ${float(exit_price):.2f}. "
                f"Check if it was manually closed or expired."
            )
            warnings.append(msg)
            log.warning(
                "reconciler_db_open_not_in_broker",
                trade_id=trade.id, occ=occ, exit_price=str(exit_price),
            )

    # Condor settlement is handled by settle_expired_condors() (also run standalone
    # right after the bell for same-day settlement). Collect the still-open condors'
    # leg OCCs FIRST so Case 2 below doesn't flag expired-but-not-yet-cleared broker
    # legs as "opened outside the bot".
    condor_leg_occs: set[str] = set()
    with sf() as session:
        for t in session.execute(
            select(Trade).where(
                Trade.strategy.in_(_CONDOR_STRATEGIES),
                Trade.closed_at.is_(None),
            )
        ).scalars():
            e = t.extra or {}
            for k in ("short_put", "long_put", "short_call", "long_call"):
                if e.get(k):
                    condor_leg_occs.add(e[k])

    warnings.extend(await settle_expired_condors(session_factory=sf))

    # An ITM short leg that got assigned leaves an equity position (100 sh/contract
    # of the underlying) that the DB settlement above does NOT clear — it lands
    # overnight and consumes all buying power. Sweep it here so a weekend assignment
    # is flattened on Monday's startup before the day's scans try to trade.
    warnings.extend(await liquidate_assignment_residue())

    # Case 2: Alpaca open but not in DB → opened outside the bot
    for occ in live_occs:
        if occ not in db_occs and occ not in condor_leg_occs:
            msg = (
                f"⚠️ Reconciler: option position {occ} found in Alpaca but "
                f"not in TradeMaster DB — was it opened manually? "
                f"Bot will NOT manage this position. Close it manually if needed."
            )
            warnings.append(msg)
            log.warning("reconciler_broker_open_not_in_db", occ=occ)

    if not warnings:
        log.info("reconciler_clean", db_open=len(db_occs), broker_open=len(live_occs))

    return warnings
