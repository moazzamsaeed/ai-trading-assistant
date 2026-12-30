"""SPY 0DTE iron-condor strategist agent.

Pipeline (entry-window job, 9:45 ET):

  1. Pull current SPY quote + ATM IV from the chain
  2. Build a candidate iron-condor plan via strategies.spy_0dte_iron_condor
  3. Ask DeepSeek V4-Pro to confirm or veto, given market state
  4. If confirmed → risk_manager.validate_signal → if approved, return signal
  5. Persist the Signal row regardless

Phase 2.2 stops at "approved plan." Order submission to Alpaca lives in
Phase 2.3 so the paper-trade execution path stays a separate review.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from agents.options.executor import execute_iron_condor
from integrations import alpaca_client
from integrations.alpaca_client import OptionQuote, StockQuote
from agents.options.condor_engine import decide_condor, vix1d_from_chain
from strategies.spy_0dte_iron_condor import (
    IronCondorBuildError,
    IronCondorPlan,
    build_condor_at_strikes,
    build_iron_condor,
)
from trademaster import indicators
from trademaster import risk_manager
from trademaster.config import get_settings
from trademaster.db import Signal as SignalRow
from trademaster.db import make_session_factory
from trademaster.logging import get_logger
from trademaster.models import Signal, SignalAction
from trademaster.options_math import delta_from_market_mid
from trademaster.risk_manager import RiskRejectionError
from trademaster.router import TaskType, route_to_model
from trademaster.market_hours import session_close_dt
from trademaster.timeutils import to_et

log = get_logger(__name__)

AGENT_NAME = "options"
UNDERLYING = "SPY"

# Tightest chain slice that contains plausible 16-delta shorts + $5 wings on either side.
CHAIN_HALF_WIDTH = Decimal("20")

PROMPT_TEMPLATE = """You are the SPY 0DTE iron-condor strategist for TradeMaster.

Current market snapshot ({timestamp}):
- SPY mid: ${spy_mid}
- ATM implied volatility: {atm_iv}
- Time of day (ET): {now_et}

Candidate iron condor (expires today, {expiry}):
- Short put : strike ${sp_strike} · delta {sp_delta} · bid ${sp_bid} · ask ${sp_ask}
- Long put  : strike ${lp_strike} · delta {lp_delta} · bid ${lp_bid} · ask ${lp_ask}
- Short call: strike ${sc_strike} · delta {sc_delta} · bid ${sc_bid} · ask ${sc_ask}
- Long call : strike ${lc_strike} · delta {lc_delta} · bid ${lc_bid} · ask ${lc_ask}
- Net credit per contract: ${credit}
- Max loss per contract:   ${max_loss}
- Risk/reward:             1:{rr}

The strategy thesis (STRATEGIES.md):
- Enter only when IV is elevated (mean-reversion edge)
- Hold time is intraday only; force close at 15:50 ET
- Defined risk; cash account

Respond with a single JSON object (no other text):

{{
  "decision": "OPEN" or "HOLD",
  "confidence": 0.0 to 1.0,
  "reasoning": "two-to-four-sentence justification grounded in IV regime, \
spread quality (bid/ask widths), and risk/reward"
}}

Reject (HOLD) if:
- IV looks subdued (would need strong evidence otherwise)
- Bid/ask spreads are wider than $0.10 on any leg (illiquid → bad fills)
- Risk/reward < 1:0.10 (credit too thin for the wing risk)
- Anything in the snapshot looks unusual
"""


# ----------------- helpers -----------------


def _atm_iv(chain: list[OptionQuote], spy_mid: Decimal) -> Decimal | None:
    """Average IV of the ATM call and put."""
    candidates = [
        q for q in chain
        if q.implied_volatility is not None and abs(q.strike - spy_mid) < Decimal("1")
    ]
    if not candidates:
        return None
    total = sum((q.implied_volatility for q in candidates), Decimal("0"))
    return total / Decimal(len(candidates))


def _enrich_chain_with_bs_greeks(
    chain: list[OptionQuote],
    *,
    spot: Decimal,
    now: datetime,
) -> list[OptionQuote]:
    """Fill in missing IV + delta from each option's market mid via BS.

    Alpaca's default (and indicative) options feed returns prices but no
    greeks. We solve IV from the market mid for every leg, then derive
    delta. Strikes whose mid is at the $0.01 minimum tick (no real
    market) get skipped — their greeks stay None and the strategy code
    treats them as untradeable.
    """
    spot_f = float(spot)
    enriched: list[OptionQuote] = []
    for q in chain:
        if q.delta is not None and q.implied_volatility is not None:
            enriched.append(q)
            continue
        # T in years from now until end-of-day on expiry (assume 4pm ET = 20:00 UTC)
        expiry_close = datetime(
            q.expiry.year, q.expiry.month, q.expiry.day, 20, 0, tzinfo=UTC
        )
        t_seconds = max((expiry_close - now).total_seconds(), 0.0)
        t_years = t_seconds / (365 * 24 * 3600)
        result = delta_from_market_mid(
            market_mid=float(q.mid),
            S=spot_f,
            K=float(q.strike),
            T=t_years,
            option_type=q.option_type,
        )
        if result is None:
            enriched.append(q)
            continue
        delta_f, iv_f = result
        enriched.append(
            OptionQuote(
                occ_symbol=q.occ_symbol,
                underlying=q.underlying,
                strike=q.strike,
                expiry=q.expiry,
                option_type=q.option_type,
                bid=q.bid,
                ask=q.ask,
                mid=q.mid,
                delta=Decimal(f"{delta_f:.4f}"),
                gamma=q.gamma,
                theta=q.theta,
                vega=q.vega,
                implied_volatility=Decimal(f"{iv_f:.4f}"),
            )
        )
    return enriched


def _format_plan_for_prompt(
    plan: IronCondorPlan,
    *,
    spy_mid: Decimal,
    atm_iv: Decimal | None,
    now: datetime,
) -> str:
    sp, lp, sc, lc = plan.short_put, plan.long_put, plan.short_call, plan.long_call
    rr = (plan.max_loss_per_contract / plan.credit_per_contract).quantize(Decimal("0.01"))
    return PROMPT_TEMPLATE.format(
        timestamp=now.isoformat(),
        spy_mid=spy_mid,
        atm_iv=(f"{atm_iv:.4f}" if atm_iv is not None else "unknown"),
        now_et=to_et(now).strftime("%H:%M ET"),
        expiry=sp.expiry.isoformat(),
        sp_strike=sp.strike, sp_delta=sp.delta, sp_bid=sp.bid, sp_ask=sp.ask,
        lp_strike=lp.strike, lp_delta=lp.delta, lp_bid=lp.bid, lp_ask=lp.ask,
        sc_strike=sc.strike, sc_delta=sc.delta, sc_bid=sc.bid, sc_ask=sc.ask,
        lc_strike=lc.strike, lc_delta=lc.delta, lc_bid=lc.bid, lc_ask=lc.ask,
        credit=plan.credit_per_contract,
        max_loss=plan.max_loss_per_contract,
        rr=rr,
    )


def _parse_decision(text: str) -> tuple[str, float | None, str]:
    """Parse the JSON envelope from the strategist. Tolerates code-fence wrapping."""
    s = text.strip()
    if s.startswith("```"):
        # Strip fenced markdown blocks: ```json\n...\n```
        s = "\n".join(line for line in s.splitlines() if not line.startswith("```"))
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        return "HOLD", None, f"unparseable strategist response: {text[:200]}"
    decision = str(obj.get("decision", "HOLD")).upper()
    if decision not in ("OPEN", "HOLD"):
        decision = "HOLD"
    confidence = obj.get("confidence")
    try:
        confidence = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    reasoning = str(obj.get("reasoning", ""))[:1500]
    return decision, confidence, reasoning


def format_manual_signal(plan: IronCondorPlan, signal: Signal) -> str:
    """Plain-language manual-trading signal for #signals.

    No options jargon. Just the four broker-ready buy/sell actions, the
    cash impact in dollars, and a one-line hold rule.
    """
    qty = plan.qty
    qty_text = f"{qty}× " if qty != 1 else ""
    return (
        f"🎯 **SPY signals — today's expiry (0DTE)**\n"
        f"\n"
        f"1. **Sell** {qty_text}**SPY ${plan.short_put.strike} PUT** "
        f"(about ${plan.short_put.mid:.2f})\n"
        f"2. **Buy** {qty_text}**SPY ${plan.long_put.strike} PUT** "
        f"(about ${plan.long_put.mid:.2f})\n"
        f"3. **Sell** {qty_text}**SPY ${plan.short_call.strike} CALL** "
        f"(about ${plan.short_call.mid:.2f})\n"
        f"4. **Buy** {qty_text}**SPY ${plan.long_call.strike} CALL** "
        f"(about ${plan.long_call.mid:.2f})\n"
        f"\n"
        f"You'll **collect about ${plan.credit_received}** cash. About "
        f"**${plan.max_loss}** of your cash gets tied up until you close.\n"
        f"\n"
        f"Hold all four until you see an EXIT message here, or close everything "
        f"by **15:50 ET** (10 min before market close)."
    )


def format_fill_confirmation(plan: IronCondorPlan, signal: Signal, execution) -> str:
    """Post-FILL #signals confirmation — the true picture after the order fills.

    Reports the exact contract count and the ACTUAL credit collected (max profit)
    from the fill, not the model-mid target. Sent instead of a pre-fill estimate so
    #signals carries one accurate number (see #152: quoted $1,120 → filled $924)."""
    qty = plan.qty
    # actual filled credit per contract ($); fall back to plan target if absent
    credit_ct = execution.credit_per_contract
    if credit_ct is None:
        credit_ct = plan.credit_per_contract
    credit_ct = Decimal(str(credit_ct))
    max_profit = (credit_ct * Decimal(qty)).quantize(Decimal("0.01"))
    # max loss = (wing width × 100 − credit) × qty, using the real filled credit
    max_loss_ct = (Decimal(str(plan.wing_width)) * Decimal("100") - credit_ct)
    max_loss = (max_loss_ct * Decimal(qty)).quantize(Decimal("0.01"))
    return (
        f"🎯 **SPY iron condor FILLED — today's expiry (0DTE)**\n"
        f"\n"
        f"**{qty} contracts** · strikes "
        f"${plan.short_put.strike}/${plan.long_put.strike} put · "
        f"${plan.short_call.strike}/${plan.long_call.strike} call\n"
        f"\n"
        f"💰 **Collected ${max_profit}** (${credit_ct}/contract) — this is your **max profit** "
        f"if SPY stays between **${plan.short_put.strike}** and **${plan.short_call.strike}** at close.\n"
        f"🛑 Max loss / collateral tied up: **${max_loss}**.\n"
        f"\n"
        f"Held to expiry unless an EXIT message posts here or the 15:45 ET force-close fires."
    )


def format_trade_telemetry(plan: IronCondorPlan, signal: Signal, execution) -> str:
    """Automated-execution telemetry for #trades (read-only)."""
    mode = get_settings().trading_mode.upper()
    pending_id = getattr(execution, "pending_id", None)
    if execution.executed:
        status = f"✅ EXECUTED ({mode}) · {execution.reason} · trade #{execution.trade_id}"
    elif pending_id is not None:
        status = (
            f"⏳ AWAITING APPROVAL ({mode}) · pending #{pending_id}\n"
            f"Run `/approve {pending_id}` to submit · `/reject {pending_id}` to skip · "
            f"`/pending` to list all"
        )
    else:
        status = f"⚠️ NOT EXECUTED ({mode}) · {execution.reason}"
    return (
        f"🤖 **Iron-condor execution** ({plan.short_put.expiry})\n"
        f"Strikes: SP ${plan.short_put.strike} / LP ${plan.long_put.strike} / "
        f"SC ${plan.short_call.strike} / LC ${plan.long_call.strike} · qty {plan.qty}\n"
        f"Target credit: ${plan.credit_per_contract}/contract · "
        f"Max loss: ${plan.max_loss_per_contract}/contract\n"
        f"{status}\n"
        f"Strategist confidence: {signal.confidence}"
    )


# ----------------- public entry point -----------------


async def run_iron_condor_strategist(
    *,
    target_short_abs_delta: Decimal = Decimal("0.16"),
    wing_width: Decimal = Decimal("5"),
    qty: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Session] | None = None,
    stock_fetcher: Callable[[str], object] = alpaca_client.get_latest_stock_quote,
    chain_fetcher: Callable[..., object] = alpaca_client.get_options_chain,
    account_fetcher: Callable[[], object] | None = None,
    executor: Callable[..., object] = execute_iron_condor,
) -> tuple[Signal, str | None, str | None]:
    """Run the full strategist pipeline.

    Returns `(signal, signals_text, trade_text)`:
      - `signals_text` is the broker-ready manual signal for #signals.
        None when HOLD or risk-rejected (don't spam manual traders with
        non-actionable noise).
      - `trade_text` is the automated-execution telemetry for #trades.
        None when HOLD or risk-rejected (no execution happened).
    """
    now = now or datetime.now(UTC)
    factory = session_factory or make_session_factory()
    expiry: date = now.date()
    qty = qty if qty is not None else get_settings().condor_contracts  # capped ≤2 in config

    # 1. SPY quote
    spy: StockQuote = await stock_fetcher(UNDERLYING)
    spy_mid = spy.mid if spy.mid > 0 else (spy.bid or spy.ask)

    # 2. Options chain (narrow window around ATM)
    chain = await chain_fetcher(
        UNDERLYING,
        expiry=expiry,
        strike_lo=spy_mid - CHAIN_HALF_WIDTH,
        strike_hi=spy_mid + CHAIN_HALF_WIDTH,
    )

    # 2b. Alpaca's indicative options feed doesn't include greeks/IV. Fill them
    # in from BS inversion on each leg's market mid — see trademaster.options_math.
    chain = _enrich_chain_with_bs_greeks(chain, spot=spy_mid, now=now)

    # 3. Build the plan. If construction fails, persist a HOLD with the error.
    try:
        plan = build_iron_condor(
            chain,
            qty=qty,
            target_short_abs_delta=target_short_abs_delta,
            wing_width=wing_width,
        )
    except IronCondorBuildError as e:
        signal = await _persist_hold(
            factory,
            reasoning=f"plan construction failed: {e}",
            extra={"error": str(e), "spy_mid": str(spy_mid)},
        )
        return signal, None, None

    atm_iv = _atm_iv(chain, spy_mid)

    # 4. Ask DeepSeek V4-Pro
    prompt = _format_plan_for_prompt(plan, spy_mid=spy_mid, atm_iv=atm_iv, now=now)
    response = await route_to_model(
        TaskType.OPTIONS_STRATEGY, prompt, session_factory=factory
    )
    decision, confidence, reasoning = _parse_decision(response.text)
    log.info(
        "options_strategist_decision",
        decision=decision,
        confidence=confidence,
        credit=str(plan.credit_per_contract),
        max_loss=str(plan.max_loss_per_contract),
    )

    extra_common = {
        "spy_mid": str(spy_mid),
        "atm_iv": str(atm_iv) if atm_iv is not None else None,
        "short_put_strike": str(plan.short_put.strike),
        "short_call_strike": str(plan.short_call.strike),
        "wing_width": str(wing_width),
        "credit_per_contract": str(plan.credit_per_contract),
        "max_loss_per_contract": str(plan.max_loss_per_contract),
        "model": response.model,
        "cost_usd": str(response.cost_usd),
    }

    if decision == "HOLD":
        signal = await _persist_hold(
            factory, reasoning=reasoning or "strategist declined", extra=extra_common
        )
        return signal, None, None

    # 5. OPEN — risk-manager gate. Failure becomes a HOLD record.
    order = plan.to_trade_order()
    open_signal = Signal(
        task_type=TaskType.OPTIONS_STRATEGY.value,
        agent=AGENT_NAME,
        action=SignalAction.OPEN,
        symbol=UNDERLYING,
        confidence=confidence,
        reasoning=reasoning,
        order=order,
        extra=extra_common,
    )

    persisted_id = await _persist(factory, open_signal, accepted=None)

    validate_kwargs: dict = {"signal_id": persisted_id, "session_factory": factory}
    if account_fetcher is not None:
        validate_kwargs["account_fetcher"] = account_fetcher
    try:
        await risk_manager.validate_signal(open_signal, **validate_kwargs)
    except RiskRejectionError as e:
        with factory() as s:
            row = s.get(SignalRow, persisted_id)
            if row is not None:
                row.accepted = False
                row.rejection_reason = str(e)
                s.commit()
        log.info("options_strategist_rejected_by_risk", reason=str(e))
        return open_signal, None, None

    with factory() as s:
        row = s.get(SignalRow, persisted_id)
        if row is not None:
            row.accepted = True
            s.commit()

    # Always emit the manual signal once risk approves — the user can act on
    # it regardless of the bot's auto-execution outcome.
    signals_text = format_manual_signal(plan, open_signal)

    # Paper mode auto-executes; live mode creates a pending_orders row
    # awaiting Discord /approve (D-014). Either way, the executor returns
    # an ExecutionResult that we surface to #trades.
    execution = await executor(
        plan,
        session_factory=factory,
        summary=signals_text,
        signal_id=persisted_id,
    )
    log.info(
        "options_strategist_execution",
        executed=execution.executed,
        reason=execution.reason,
        trade_id=execution.trade_id,
        pending_id=getattr(execution, "pending_id", None),
    )
    trade_text = format_trade_telemetry(plan, open_signal, execution)
    return open_signal, signals_text, trade_text


async def _prior_day_adx(
    daily_fetcher: Callable[..., object], *, now: datetime,
) -> float | None:
    """Prior-day Wilder ADX(14) on SPY daily bars — the condor's regime gate.
    Excludes today's partial bar so there's no lookahead. Fail-open → None."""
    try:
        bars = await daily_fetcher(UNDERLYING, limit=40)
    except Exception as e:  # noqa: BLE001
        log.warning("condor_prior_adx_fetch_failed", error=str(e))
        return None
    today = to_et(now).date()
    prior = [b for b in bars if to_et(b.timestamp).date() < today]
    val = indicators.adx(prior, period=14)
    return float(val) if val is not None else None


async def run_deterministic_condor(
    *,
    qty: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Session] | None = None,
    stock_fetcher: Callable[[str], object] = alpaca_client.get_latest_stock_quote,
    chain_fetcher: Callable[..., object] = alpaca_client.get_options_chain,
    daily_fetcher: Callable[..., object] = alpaca_client.get_daily_bars,
    account_fetcher: Callable[[], object] | None = None,
    executor: Callable[..., object] = execute_iron_condor,
) -> tuple[Signal, str | None, str | None]:
    """LLM-FREE iron-condor pipeline — the deterministic VRP condor.

    Mirrors run_iron_condor_strategist's plumbing (persist/risk/execute) but the
    DECISION comes from agents.options.condor_engine.decide_condor() instead of an
    LLM: calm-day regime filter (prior-day ADX<25 & VIX1D<40), strikes at 0.5× the
    VIX1D expected move, $5 wings. VIX1D is derived live from the chain.
    """
    now = now or datetime.now(UTC)
    factory = session_factory or make_session_factory()
    expiry: date = now.date()
    qty = qty if qty is not None else get_settings().condor_contracts  # capped ≤2 in config

    spy: StockQuote = await stock_fetcher(UNDERLYING)
    spy_mid = spy.mid if spy.mid > 0 else (spy.bid or spy.ask)
    spot = float(spy_mid)

    prior_adx = await _prior_day_adx(daily_fetcher, now=now)

    chain = await chain_fetcher(
        UNDERLYING, expiry=expiry,
        strike_lo=spy_mid - CHAIN_HALF_WIDTH, strike_hi=spy_mid + CHAIN_HALF_WIDTH,
    )
    chain = _enrich_chain_with_bs_greeks(chain, spot=spy_mid, now=now)

    now_et = to_et(now)
    close_et = session_close_dt(now)  # 13:00 on half days, else 16:00
    mtc = max((close_et - now_et).total_seconds() / 60.0, 1.0)
    vix1d = vix1d_from_chain(chain, spot, mtc)

    decision = decide_condor(
        spot, vix1d, prior_adx, mtc, max_adx=get_settings().condor_max_adx
    )
    log.info("condor_engine_decision", action=decision.action, reason=decision.reason,
             vix1d=vix1d, prior_adx=prior_adx)

    extra = {
        "engine": decision.version, "spy_mid": str(spy_mid),
        "vix1d": f"{vix1d:.2f}" if vix1d is not None else None,
        "prior_adx": f"{prior_adx:.2f}" if prior_adx is not None else None,
        "expected_move": f"{decision.expected_move:.2f}" if decision.expected_move else None,
    }

    if not decision.is_trade:
        sig = await _persist_hold(factory, reasoning=decision.reason, extra=extra)
        return sig, None, None

    # build the condor at the engine's target strikes
    try:
        plan = build_condor_at_strikes(
            chain,
            short_put=Decimal(str(decision.short_put)),
            long_put=Decimal(str(decision.long_put)),
            short_call=Decimal(str(decision.short_call)),
            long_call=Decimal(str(decision.long_call)),
            qty=qty,
        )
    except IronCondorBuildError as e:
        extra["error"] = str(e)
        sig = await _persist_hold(factory, reasoning=f"condor build failed: {e}", extra=extra)
        return sig, None, None

    extra.update({
        "short_put_strike": str(plan.short_put.strike),
        "short_call_strike": str(plan.short_call.strike),
        "wing_width": str(plan.wing_width),
        "credit_per_contract": str(plan.credit_per_contract),
        "max_loss_per_contract": str(plan.max_loss_per_contract),
    })

    order = plan.to_trade_order()
    open_signal = Signal(
        task_type=TaskType.OPTIONS_STRATEGY.value, agent=AGENT_NAME,
        action=SignalAction.OPEN, symbol=UNDERLYING, confidence=1.0,
        reasoning=decision.reason, order=order, extra=extra,
    )
    persisted_id = await _persist(factory, open_signal, accepted=None)

    validate_kwargs: dict = {"signal_id": persisted_id, "session_factory": factory}
    if account_fetcher is not None:
        validate_kwargs["account_fetcher"] = account_fetcher
    try:
        await risk_manager.validate_signal(open_signal, **validate_kwargs)
    except RiskRejectionError as e:
        with factory() as s:
            row = s.get(SignalRow, persisted_id)
            if row is not None:
                row.accepted = False
                row.rejection_reason = str(e)
                s.commit()
        log.info("condor_rejected_by_risk", reason=str(e))
        return open_signal, None, None

    with factory() as s:
        row = s.get(SignalRow, persisted_id)
        if row is not None:
            row.accepted = True
            s.commit()

    # Pre-fill manual signal — used ONLY as the executor's stored summary (live
    # /approve flow re-reads it). It is NOT posted to #signals; the posted alert is
    # built AFTER the fill below so #signals shows the TRUE filled credit, not the
    # optimistic model-mid target (which overstated it ~18% — e.g. #152 $1,120→$924).
    pre_fill_summary = format_manual_signal(plan, open_signal)
    execution = await executor(
        plan, session_factory=factory, summary=pre_fill_summary, signal_id=persisted_id,
    )
    log.info("condor_execution", executed=execution.executed, reason=execution.reason,
             trade_id=execution.trade_id, pending_id=getattr(execution, "pending_id", None))

    # One #signals alert, with the true picture:
    #   * paper fill → post the fill confirmation (actual credit, qty, max profit).
    #   * live pending → post the pre-fill manual signal so the user knows what to
    #     /approve (there's no fill yet); the true numbers land on the exit alert.
    #   * rejected/failed → no #signals post (nothing was opened).
    if execution.executed:
        signals_text = format_fill_confirmation(plan, open_signal, execution)
    elif getattr(execution, "pending_id", None) is not None:
        signals_text = pre_fill_summary
    else:
        signals_text = None
    trade_text = format_trade_telemetry(plan, open_signal, execution)
    return open_signal, signals_text, trade_text


# ----------------- persistence helpers -----------------


async def _persist_hold(
    factory: Callable[[], Session],
    *,
    reasoning: str,
    extra: dict,
) -> Signal:
    sig = Signal(
        task_type=TaskType.OPTIONS_STRATEGY.value,
        agent=AGENT_NAME,
        action=SignalAction.HOLD,
        symbol=UNDERLYING,
        reasoning=reasoning,
        extra=extra,
    )
    await _persist(factory, sig, accepted=True)
    return sig


async def _persist(
    factory: Callable[[], Session],
    sig: Signal,
    *,
    accepted: bool | None,
) -> int:
    with factory() as s:
        row = SignalRow(
            task_type=sig.task_type,
            agent=sig.agent,
            action=sig.action.value,
            symbol=sig.symbol,
            confidence=sig.confidence,
            reasoning=sig.reasoning,
            payload=sig.extra,
            accepted=accepted,
        )
        s.add(row)
        s.commit()
        return int(row.id)
