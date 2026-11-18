"""Iron-condor exit-monitor tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest

from agents.options import exit_monitor as em
from agents.options.exit_monitor import (
    _decide_exit,
    run_exit_monitor,
)
from integrations.alpaca_client import OptionQuote, OrderResult, StockQuote
from trademaster.db import Base, Trade, make_engine, make_session_factory


@pytest.fixture
def session_factory():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


# ----------------- _decide_exit -----------------


def test_decide_exit_no_profit_target():
    # 50% of credit captured is NOT an exit anymore — we hold winners to expiry
    exit_, _ = _decide_exit(
        credit_received=Decimal("80"), exit_debit=Decimal("40"), force=False
    )
    assert not exit_


def test_decide_exit_stop_loss_1_5x():
    # stop fires at debit ≥ 2.5 × credit (1.5× loss). 80 → 200 threshold.
    exit_, why = _decide_exit(
        credit_received=Decimal("80"), exit_debit=Decimal("200"), force=False
    )
    assert exit_ and why == "stop_loss_1.5x"


def test_decide_exit_below_stop_holds():
    # debit 199 < 200 threshold → hold
    exit_, _ = _decide_exit(
        credit_received=Decimal("80"), exit_debit=Decimal("199"), force=False
    )
    assert not exit_


def test_decide_exit_force_overrides():
    exit_, why = _decide_exit(
        credit_received=Decimal("80"), exit_debit=Decimal("100"), force=True
    )
    assert exit_ and "force_close" in why


# ----------------- fixtures -----------------


def _q(occ: str, *, bid: str, ask: str, kind: str, strike: int) -> OptionQuote:
    b, a = Decimal(bid), Decimal(ask)
    return OptionQuote(
        occ_symbol=occ,
        underlying="SPY",
        strike=Decimal(strike),
        expiry=date(2026, 5, 11),
        option_type=kind,
        bid=b, ask=a, mid=(b + a) / 2,
        delta=None, gamma=None, theta=None, vega=None,
        implied_volatility=None,
    )


def _ic_trade(session_factory, *, qty: int = 1, credit: str = "80.00") -> int:
    """Persist an open iron condor and return its row id."""
    legs = {
        "short_put": "SPY260511P00495000",
        "long_put":  "SPY260511P00490000",
        "short_call": "SPY260511C00505000",
        "long_call":  "SPY260511C00510000",
    }
    with session_factory() as s:
        row = Trade(
            symbol="SPY",
            asset_class="option",
            side="sell",
            strategy="spy_0dte_ic",
            qty=Decimal(qty),
            entry_price=Decimal(credit),
            alpaca_order_id="open_1",
            opened_at=datetime(2026, 5, 11, 13, 45, tzinfo=UTC),
            extra={
                **legs,
                "structure": "iron_condor",
                "wing_width": "5",
                "credit_per_contract": credit,
                "max_loss_per_contract": "420.00",
                "expiry": "2026-05-11",
            },
        )
        s.add(row)
        s.commit()
        return int(row.id)


def _chain_at_debit(target_debit_per_share: Decimal) -> list[OptionQuote]:
    """Build a fresh chain whose exit-debit math sums to `target_debit_per_share`.

    exit per share = (sp.ask + sc.ask) - (lp.bid + lc.bid)
    Distribute symmetrically: sp.ask = sc.ask = X, lp.bid = lc.bid = Y → 2X - 2Y = D
    """
    half = target_debit_per_share / Decimal("4")
    raw_y = Decimal("0.50") - half
    if raw_y < Decimal("0.01"):
        y = Decimal("0.01")
        x = y + target_debit_per_share / Decimal("2")
    else:
        y = raw_y
        x = Decimal("0.50") + half
    return [
        _q("SPY260511P00495000", bid=str(x - Decimal("0.05")), ask=str(x),
           kind="put", strike=495),
        _q("SPY260511P00490000", bid=str(y), ask=str(y + Decimal("0.05")),
           kind="put", strike=490),
        _q("SPY260511C00505000", bid=str(x - Decimal("0.05")), ask=str(x),
           kind="call", strike=505),
        _q("SPY260511C00510000", bid=str(y), ask=str(y + Decimal("0.05")),
           kind="call", strike=510),
    ]


def _fake_fill(price_per_share: str) -> OrderResult:
    return OrderResult(
        order_id="close_1",
        status="filled",
        filled_avg_price=Decimal(price_per_share),
        filled_qty=Decimal("1"),
        submitted_at=datetime.now(UTC),
        raw_status="filled",
    )


def _stock_fetcher(mid: str):
    """Async SPY spot fetcher for the smart force-close gate. The test condor's
    shorts are 495/505, so mid ~500 = comfortably inside; 495/505 = at a strike."""
    m = Decimal(mid)
    async def _f(_symbol):
        return StockQuote(
            symbol="SPY", bid=m - Decimal("0.01"), ask=m + Decimal("0.01"),
            mid=m, timestamp=datetime.now(UTC),
        )
    return _f


# ----------------- monitor scenarios -----------------


async def test_monitor_holds_when_neither_threshold_hit(session_factory):
    trade_id = _ic_trade(session_factory)

    # Debit per contract ~$100 (entry credit $80 → in moderate-loss zone, < 2x stop).
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("must not submit close order when holding")

    async def waiter(*_a, **_k):
        return _fake_fill("0")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        force_close=False,
    )
    assert len(results) == 1
    r = results[0]
    assert r["trade_id"] == trade_id
    assert r["status"] == "hold"
    assert Decimal(r["credit"]) == Decimal("80")
    assert Decimal(r["exit_debit"]) == Decimal("100.00")

    with session_factory() as s:
        row = s.get(Trade, trade_id)
        assert row.closed_at is None


async def test_monitor_holds_at_half_credit_no_profit_target(session_factory):
    # NO profit target on the deterministic condor — capturing 50% of credit
    # ($40 debit vs $80 credit) must HOLD (winners ride to the force-close).
    trade_id = _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("0.40"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("should not submit a close on a held winner")

    async def waiter(_id, *, timeout_s):
        raise AssertionError("should not wait on a held winner")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        force_close=False,
    )
    assert results[0]["status"] == "hold"
    with session_factory() as s:
        assert s.get(Trade, trade_id).closed_at is None


async def test_monitor_closes_at_stop_loss(session_factory):
    trade_id = _ic_trade(session_factory)

    # 1.5x stop fires when debit >= 2.5 * credit = $200. Push debit to $260.
    chain = _chain_at_debit(Decimal("2.60"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        return OrderResult(
            order_id="close_1",
            status="new",
            filled_avg_price=None,
            filled_qty=Decimal("0"),
            submitted_at=datetime.now(UTC),
            raw_status="new",
        )

    async def waiter(_id, *, timeout_s):
        return _fake_fill("2.65")  # actual fill slightly worse

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        force_close=False,
    )
    assert results[0]["reason"] == "stop_loss_1.5x"
    with session_factory() as s:
        row = s.get(Trade, trade_id)
        assert row.realized_pnl_usd == Decimal("80.00") - Decimal("265.00")  # -185


async def test_monitor_force_closes_regardless(session_factory):
    _ic_trade(session_factory)

    # Modest debit that wouldn't normally trigger.
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        return OrderResult(
            order_id="close_1",
            status="new",
            filled_avg_price=None,
            filled_qty=Decimal("0"),
            submitted_at=datetime.now(UTC),
            raw_status="new",
        )

    async def waiter(_id, *, timeout_s):
        return _fake_fill("1.00")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        stock_fetcher=_stock_fetcher("495"),  # AT the short put → near strike → close
        force_close=True,
    )
    assert "force_close" in results[0]["reason"]
    assert results[0]["status"] == "closed"


async def test_force_close_lets_comfortably_inside_condor_expire(session_factory):
    """Smart force-close: a condor comfortably inside its shorts (SPY mid-range) is
    left to EXPIRE for free at the deadline — no exit order is submitted."""
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("0.10"))  # cheap to close, both shorts worthless

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("must NOT submit a close for a comfortably-inside condor")

    async def waiter(*_a, **_k):
        raise AssertionError("must NOT wait — nothing was submitted")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        stock_fetcher=_stock_fetcher("500"),  # dead-center of 495-505 → expire free
        force_close=True,
    )
    assert results[0]["status"] == "expire_inside"


async def test_force_close_still_closes_when_spot_unknown(session_factory):
    """Fail-safe: if the spot feed errors at the deadline, we CLOSE rather than
    gamble on a position we can't evaluate."""
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        return OrderResult(order_id="c", status="new", filled_avg_price=None,
                           filled_qty=Decimal("0"), submitted_at=datetime.now(UTC),
                           raw_status="new")

    async def waiter(_id, *, timeout_s):
        return _fake_fill("1.00")

    async def broken_stock(_sym):
        raise RuntimeError("stock feed down")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher, submitter=submitter, waiter=waiter,
        stock_fetcher=broken_stock, force_close=True,
    )
    assert results[0]["status"] == "closed"


# ----------------- distance-aware stop (opt-in) -----------------


async def test_distance_aware_stop_suppressed_when_inside(session_factory, monkeypatch):
    """Distance-aware ON: the 1.5× stop is SUPPRESSED (held) when SPY is comfortably
    inside its shorts — the thin-credit OTM-approach whipsaw we want to avoid."""
    monkeypatch.setattr(em.get_settings(), "condor_distance_aware_stop", True)
    trade_id = _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("2.60"))  # $260 debit → the 1.5× stop would fire

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("must NOT close a stop that's suppressed inside the shorts")

    async def waiter(*_a, **_k):
        raise AssertionError("must NOT wait — nothing was submitted")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter,
        stock_fetcher=_stock_fetcher("500"),  # dead-center of 495-505 → suppress
        force_close=False,
    )
    assert results[0]["status"] == "stop_suppressed_inside"
    assert results[0]["reason"] == "stop_loss_1.5x"
    with session_factory() as s:
        assert s.get(Trade, trade_id).closed_at is None  # still open → can fire later


async def test_distance_aware_stop_fires_at_strike(session_factory, monkeypatch):
    """Distance-aware ON: once SPY reaches a short strike (a real breach), the stop
    fires and closes normally."""
    monkeypatch.setattr(em.get_settings(), "condor_distance_aware_stop", True)
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("2.60"))

    async def chain_fetcher(*_a, **_k):
        return chain

    submitted: dict = {}
    async def submitter(**kw):
        submitted.update(kw)
        return OrderResult(order_id="c1", status="new", filled_avg_price=None,
                           filled_qty=Decimal("0"), submitted_at=datetime.now(UTC),
                           raw_status="new")

    async def waiter(_id, *, timeout_s):
        return _fake_fill("2.65")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter,
        stock_fetcher=_stock_fetcher("505"),  # AT the short call → real breach → fire
        force_close=False,
    )
    assert results[0]["reason"] == "stop_loss_1.5x"
    assert results[0]["status"] == "closed"
    assert submitted, "a close order must be submitted once SPY reaches the strike"


async def test_distance_aware_stop_fires_when_spot_unknown(session_factory, monkeypatch):
    """Fail-safe: distance-aware ON but the spot feed errors → the stop still FIRES
    (we don't ride a losing position blind)."""
    monkeypatch.setattr(em.get_settings(), "condor_distance_aware_stop", True)
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("2.60"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        return OrderResult(order_id="c", status="new", filled_avg_price=None,
                           filled_qty=Decimal("0"), submitted_at=datetime.now(UTC),
                           raw_status="new")

    async def waiter(_id, *, timeout_s):
        return _fake_fill("2.65")

    async def broken_stock(_sym):
        raise RuntimeError("stock feed down")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter,
        stock_fetcher=broken_stock, force_close=False,
    )
    assert results[0]["reason"] == "stop_loss_1.5x"
    assert results[0]["status"] == "closed"


# ----------------- assignment config (opt-in, SPY-only) -----------------


async def test_assignment_config_legs_out_only_the_near_short(session_factory, monkeypatch):
    """Assignment config ON: at the deadline near a short strike, buy back ONLY the
    at-risk short leg (single-leg), NOT the 4-leg combo, and leave the far short + longs."""
    monkeypatch.setattr(em.get_settings(), "condor_assignment_close", True)
    monkeypatch.setattr(em.get_settings(), "condor_assign_close_buffer_pct", 0.003)
    trade_id = _ic_trade(session_factory)  # shorts 495/505
    chain = _chain_at_debit(Decimal("0.50"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("assignment config must NOT submit the 4-leg close")

    legout: list[str] = []
    async def single_leg_closer(*, qty, occ_symbol, limit_price):
        legout.append(occ_symbol)
        return OrderResult(order_id="lo", status="filled", filled_avg_price=Decimal("0.50"),
                           filled_qty=Decimal(str(qty)), submitted_at=datetime.now(UTC),
                           raw_status="filled")

    async def waiter(_id, *, timeout_s):
        return _fake_fill("0.50")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, single_leg_closer=single_leg_closer,
        stock_fetcher=_stock_fetcher("505"),  # AT the short call → call near, put far
        force_close=True,
    )
    assert results[0]["status"] == "assignment_closed"
    assert results[0]["legs_closed"] == ["call"]  # only the near short closed
    assert len(legout) == 1  # exactly one single-leg buy-to-close
    with session_factory() as s:
        row = s.get(Trade, trade_id)
        # residual (longs + far short) is left for the reconciler → not marked closed
        assert row.closed_at is None
        # the buyback record MUST persist (JSON dict-copy) so the reconciler can price it
        closed_legs = (row.extra or {}).get("assignment_legs_closed")
        assert closed_legs and closed_legs[0]["side"] == "call"


async def test_assignment_config_skips_already_legged_out(session_factory, monkeypatch):
    """Idempotency: a trade already legged out (assignment_legs_closed in extra) is NOT
    re-processed on a later pass — no re-fired leg-out, no stale 4-leg close."""
    monkeypatch.setattr(em.get_settings(), "condor_assignment_close", True)
    trade_id = _ic_trade(session_factory)
    with session_factory() as s:
        row = s.get(Trade, trade_id)
        row.extra = {**(row.extra or {}),
                     "assignment_legs_closed": [{"side": "call", "fill": "0.04",
                                                 "status": "filled", "occ": "x"}]}
        s.commit()
    chain = _chain_at_debit(Decimal("2.60"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("must NOT 4-leg close an already-legged-out trade")

    async def single_leg_closer(**_):
        raise AssertionError("must NOT re-fire the leg-out")

    async def waiter(*_a, **_k):
        raise AssertionError("must NOT wait — nothing submitted")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, single_leg_closer=single_leg_closer,
        stock_fetcher=_stock_fetcher("505"), force_close=True,
    )
    assert results[0]["status"] == "assignment_closed_already"


async def test_assignment_config_lets_comfortably_inside_expire(session_factory, monkeypatch):
    """Assignment config ON but SPY dead-center → still expire free, no leg-out."""
    monkeypatch.setattr(em.get_settings(), "condor_assignment_close", True)
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("0.10"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("nothing to close when comfortably inside")

    async def single_leg_closer(**_):
        raise AssertionError("no leg-out when comfortably inside")

    async def waiter(*_a, **_k):
        raise AssertionError("no wait when nothing submitted")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, single_leg_closer=single_leg_closer,
        stock_fetcher=_stock_fetcher("500"),  # dead-center of 495-505
        force_close=True,
    )
    assert results[0]["status"] == "expire_inside"


async def test_assignment_config_off_still_4leg_closes(session_factory, monkeypatch):
    """Flag OFF (default): near-strike deadline still uses the 4-leg close, never the
    single-leg leg-out — backward compatibility for the live SPY setup."""
    monkeypatch.setattr(em.get_settings(), "condor_assignment_close", False)
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    submitted: dict = {}
    async def submitter(**kw):
        submitted.update(kw)
        return OrderResult(order_id="c1", status="new", filled_avg_price=None,
                           filled_qty=Decimal("0"), submitted_at=datetime.now(UTC),
                           raw_status="new")

    async def single_leg_closer(**_):
        raise AssertionError("flag off → must not leg out")

    async def waiter(_id, *, timeout_s):
        return _fake_fill("1.00")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, single_leg_closer=single_leg_closer,
        stock_fetcher=_stock_fetcher("505"), force_close=True,
    )
    assert results[0]["status"] == "closed"
    assert submitted, "flag off must still submit the 4-leg close"


# ----------------- stop single-leg fallback (opt-in) -----------------


async def test_stop_single_leg_fallback_on_mleg_failure(session_factory, monkeypatch):
    """Legacy path (single_leg OFF → MLEG first): when the 4-leg MLEG stop-close fails
    to fill, the UNCONDITIONAL fallback buys back BOTH shorts single-leg (the
    2026-09-16 FOMC bug: MLEG canceled, loss rode to -$6k)."""
    monkeypatch.setattr(em.get_settings(), "condor_stop_single_leg", False)
    trade_id = _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("2.60"))  # pushes the 1.5x stop

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):  # MLEG close accepted but never fills
        return OrderResult(order_id="mleg1", status="new", filled_avg_price=None,
                           filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="new")

    async def waiter(oid, *, timeout_s):
        if str(oid).startswith("lo_"):
            return _fake_fill("0.50")            # single-leg buy-backs fill
        return OrderResult(order_id=oid, status="canceled", filled_avg_price=None,
                           filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="canceled")

    cancelled: list = []
    async def canceller(oid):
        cancelled.append(oid)

    legout: list[str] = []
    async def single_leg_closer(*, qty, occ_symbol, limit_price):
        legout.append(occ_symbol)
        return OrderResult(order_id="lo_" + occ_symbol[-4:], status="filled",
                           filled_avg_price=Decimal("0.50"), filled_qty=Decimal(str(qty)),
                           submitted_at=datetime.now(UTC), raw_status="filled")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, canceller=canceller,
        single_leg_closer=single_leg_closer, stock_fetcher=_stock_fetcher("500"),
        force_close=False,
    )
    assert results[0]["status"] == "assignment_closed"
    assert sorted(results[0]["legs_closed"]) == ["call", "put"]  # BOTH shorts flattened
    assert len(legout) == 2
    with session_factory() as s:
        rec = (s.get(Trade, trade_id).extra or {}).get("assignment_legs_closed")
        assert rec and len(rec) == 2  # persisted for the reconciler


async def test_stop_single_leg_first_skips_mleg(session_factory, monkeypatch):
    """single_leg ON: the stop goes SINGLE-LEG FIRST — buys back BOTH shorts directly,
    never touching the flaky 4-leg MLEG combo."""
    monkeypatch.setattr(em.get_settings(), "condor_stop_single_leg", True)
    trade_id = _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("2.60"))  # pushes the 1.5x stop

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("single-leg-first must NOT submit the 4-leg MLEG close")

    legout: list[str] = []
    async def single_leg_closer(*, qty, occ_symbol, limit_price):
        legout.append(occ_symbol)
        return OrderResult(order_id="lo_" + occ_symbol[-4:], status="filled",
                           filled_avg_price=Decimal("0.50"), filled_qty=Decimal(str(qty)),
                           submitted_at=datetime.now(UTC), raw_status="filled")

    async def waiter(oid, *, timeout_s):
        return _fake_fill("0.50")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, single_leg_closer=single_leg_closer,
        stock_fetcher=_stock_fetcher("500"), force_close=False,
    )
    assert results[0]["status"] == "assignment_closed"
    assert results[0]["reason"] == "stop_loss_1.5x"
    assert sorted(results[0]["legs_closed"]) == ["call", "put"]  # both shorts, single-leg
    assert len(legout) == 2
    with session_factory() as s:
        assert (s.get(Trade, trade_id).extra or {}).get("assignment_legs_closed")
    # real-time close alert must be emitted (the single-leg path was previously silent)
    alert = results[0].get("signal_text")
    assert alert and "CLOSED" in alert and "stop loss" in alert.lower()


async def test_assignment_config_leg_out_emits_close_alert(session_factory, monkeypatch):
    """The assignment-config leg-out at the deadline also emits a real-time #signals alert."""
    monkeypatch.setattr(em.get_settings(), "condor_assignment_close", True)
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("0.50"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_):
        raise AssertionError("assignment config must NOT submit the 4-leg close")

    async def single_leg_closer(*, qty, occ_symbol, limit_price):
        return OrderResult(order_id="lo", status="filled", filled_avg_price=Decimal("0.50"),
                           filled_qty=Decimal(str(qty)), submitted_at=datetime.now(UTC),
                           raw_status="filled")

    async def waiter(_id, *, timeout_s):
        return _fake_fill("0.50")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, single_leg_closer=single_leg_closer,
        stock_fetcher=_stock_fetcher("505"), force_close=True,
    )
    assert results[0]["status"] == "assignment_closed"
    alert = results[0].get("signal_text")
    assert alert and "CLOSED" in alert and "leg-out" in alert.lower()


async def test_monitor_skips_trade_with_missing_legs(session_factory):
    with session_factory() as s:
        row = Trade(
            symbol="SPY",
            asset_class="option",
            side="sell",
            strategy="spy_0dte_ic",
            qty=Decimal(1),
            entry_price=Decimal("80"),
            opened_at=datetime.now(UTC),
            extra={"structure": "iron_condor"},  # legs missing
        )
        s.add(row)
        s.commit()
        trade_id = int(row.id)

    async def chain_fetcher(*_a, **_k):
        raise AssertionError("should not fetch chain when legs missing")

    async def submitter(**_):
        raise AssertionError("should not submit when legs missing")

    async def waiter(*_a, **_k):
        raise AssertionError("should not wait when legs missing")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        force_close=False,
    )
    assert results == [{"trade_id": trade_id, "status": "missing_legs"}]


async def test_monitor_skips_trade_when_quote_missing(session_factory):
    _ic_trade(session_factory)

    # Return a chain without any of the expected OCC symbols.
    async def chain_fetcher(*_a, **_k):
        return [_q("SPY260511P00400000", bid="1", ask="1.1", kind="put", strike=400)]

    async def submitter(**_):
        raise AssertionError("should not submit when quote missing")

    async def waiter(*_a, **_k):
        raise AssertionError("should not wait when quote missing")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        force_close=False,
    )
    assert results[0]["status"] == "no_quotes"


async def test_force_close_auto_after_1545_et():
    """Internal: now at/after 15:45 ET sets force=True without an explicit arg
    (moved 15:50 → 15:45 so the primary close runs while the position is whole)."""
    assert em.FORCE_CLOSE_AFTER == time(15, 45)
    assert time(15, 45) >= em.FORCE_CLOSE_AFTER
    assert time(15, 44) < em.FORCE_CLOSE_AFTER


# ----------------- error isolation / stuck-order handling -----------------


async def test_quote_fetch_timeout_reports_check_skipped_not_close_failed(session_factory):
    """A chain-fetch timeout happens before any close is decided — report it as a
    skipped check (no order sent), not "close failed" (2026-10-29 #201 false alarm)."""
    tid = _ic_trade(session_factory)

    async def chain_fetcher(*_a, **_k):
        raise TimeoutError("data.alpaca.markets read timed out")

    async def submitter(**_k):
        raise AssertionError("must not submit without quotes")

    async def waiter(*_a, **_k):
        return _fake_fill("1.00")

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        force_close=False,
    )
    r = results[0]
    assert r["status"] == "quote_fetch_failed"
    assert r["error_sig"] == f"{tid}:quote_fetch"
    assert "No close was attempted" in r["error_text"]
    assert "close failed" not in r["error_text"]
    with session_factory() as s:
        assert s.get(Trade, tid).closed_at is None


async def test_exit_monitor_isolates_one_trade_error(session_factory):
    """A broker exception on one trade must not abort the sweep — the second trade
    is still attempted and both surface as result dicts (run_exit_monitor never
    raises), leaving both positions open to retry."""
    id1 = _ic_trade(session_factory)
    id2 = _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    calls = {"n": 0}

    async def submitter(**_k):
        calls["n"] += 1
        raise RuntimeError("boom from broker")

    async def waiter(*_a, **_k):
        return _fake_fill("1.00")

    async def canceller(_oid):
        return None

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        canceller=canceller,
        force_close=True,
    )
    assert calls["n"] == 2  # both trades attempted despite the first failing
    assert len(results) == 2
    assert {r["status"] for r in results} == {"submit_error"}
    assert all(r["error_text"].startswith("⚠️") for r in results)
    with session_factory() as s:
        assert s.get(Trade, id1).closed_at is None
        assert s.get(Trade, id2).closed_at is None


async def test_exit_monitor_cancels_stale_order_on_qty_held(session_factory):
    """`insufficient qty available` (code 40310000) means a resting order still
    holds the legs. The monitor cancels that related order (cancel-replace) and
    returns a retry-safe status rather than looping on the same rejection."""
    _ic_trade(session_factory)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_k):
        raise RuntimeError(
            '{"available":"0","code":40310000,"existing_qty":"2",'
            '"held_for_orders":"2","message":"insufficient qty available for order '
            '(requested: 2, available: 0)","related_orders":["stale-123"],'
            '"symbol":"SPY260511P00495000"}'
        )

    async def waiter(*_a, **_k):
        return _fake_fill("1.00")

    cancelled: list[str] = []

    async def canceller(oid):
        cancelled.append(oid)

    results = await run_exit_monitor(
        session_factory=session_factory,
        chain_fetcher=chain_fetcher,
        submitter=submitter,
        waiter=waiter,
        canceller=canceller,
        force_close=True,
    )
    assert cancelled == ["stale-123"]  # the stale resting order was cancelled
    assert results[0]["status"] == "submit_error_qty_held"
    assert results[0]["error_sig"].endswith(":qty_held")


async def test_exit_monitor_position_shortfall_not_reported_as_held(session_factory):
    """Live #124 (2026-07-20): 40310000 with `held_for_orders:0` and available <
    requested is a POSITION SHORTFALL, not a held quantity. The old code cancelled
    nothing yet reported 'held by a resting order (cancelled: none found)'. It must
    now classify this distinctly, not call the canceller, and say the reconciler
    will settle."""
    _ic_trade(session_factory, qty=2)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_k):
        raise RuntimeError(
            '{"available":"1","code":40310000,"existing_qty":"1",'
            '"held_for_orders":"0","message":"insufficient qty available for order '
            '(requested: 2, available: 1)","symbol":"SPY260720P00741000"}'
        )

    async def waiter(*_a, **_k):
        return _fake_fill("1.00")

    cancelled: list[str] = []

    async def canceller(oid):
        cancelled.append(oid)

    # Leg-level fallback: the short put (495) was pre-exercised, but the other three
    # legs are still held — the fallback should flatten them.
    from types import SimpleNamespace
    held = [
        SimpleNamespace(symbol="SPY260511P00490000", qty=Decimal("2")),   # long put
        SimpleNamespace(symbol="SPY260511C00505000", qty=Decimal("-2")),  # short call
        SimpleNamespace(symbol="SPY260511C00510000", qty=Decimal("2")),   # long call
    ]

    async def position_fetcher():
        return held

    closed_legs: list[str] = []

    async def position_closer(sym):
        closed_legs.append(sym)
        return "ok"

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, canceller=canceller,
        stock_fetcher=_stock_fetcher("495"),  # near strike → gate lets it submit
        position_fetcher=position_fetcher, position_closer=position_closer,
        force_close=True,
    )
    assert cancelled == []  # nothing is held → canceller must NOT be called
    assert results[0]["status"] == "submit_error_qty_short"
    assert results[0]["error_sig"].endswith(":qty_short")
    # the three still-open legs were flattened; the exercised short put wasn't present
    assert set(closed_legs) == {
        "SPY260511P00490000", "SPY260511C00505000", "SPY260511C00510000",
    }
    assert set(results[0]["flattened_legs"]) == set(closed_legs)
    assert "held by a resting order" not in results[0]["error_text"]
    assert "settle the remainder at expiry" in results[0]["error_text"]


async def test_exit_monitor_intent_mismatch_reported_calmly(session_factory):
    """Live #125 (2026-07-21): a first-touch 42210000 `position intent mismatch` at
    the 15:50 force-close. No order rests; the reconciler settles at expiry. It must
    be classified separately and surfaced as info (ℹ️), not a ⚠️ close failure."""
    _ic_trade(session_factory, qty=2)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_k):
        raise RuntimeError(
            '{"code":42210000,"message":"position intent mismatch, '
            'inferred: buy_to_open, specified: buy_to_close"}'
        )

    async def waiter(*_a, **_k):
        return _fake_fill("1.00")

    cancelled: list[str] = []

    async def canceller(oid):
        cancelled.append(oid)

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, canceller=canceller, force_close=True,
    )
    assert cancelled == []
    assert results[0]["status"] == "submit_error_intent_mismatch"
    assert results[0]["error_sig"].endswith(":intent_mismatch")
    assert "settle at expiry" in results[0]["error_text"]


async def test_exit_monitor_cancels_unfilled_close_order(session_factory):
    """Live #126 (2026-07-22): the marketable force-close order sat `new` past the
    fill timeout and was abandoned live, holding the legs' quantity until the DAY
    TIF expired it. The monitor must now cancel any close order that doesn't reach
    a dead status, so the position is clean for the reconciler / next sweep."""
    _ic_trade(session_factory, qty=2)
    chain = _chain_at_debit(Decimal("1.00"))

    async def chain_fetcher(*_a, **_k):
        return chain

    async def submitter(**_k):
        return OrderResult(
            order_id="stuck-new-1", status="new", filled_avg_price=None,
            filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="new",
        )

    async def waiter(_id, *, timeout_s):
        # never fills — returns the still-live `new` order after the wait
        return OrderResult(
            order_id="stuck-new-1", status="new", filled_avg_price=None,
            filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="new",
        )

    cancelled: list[str] = []

    async def canceller(oid):
        cancelled.append(oid)

    legout: list[str] = []
    async def single_leg_closer(*, qty, occ_symbol, limit_price):
        legout.append(occ_symbol)
        return OrderResult(order_id="lo_" + occ_symbol[-4:], status="filled",
                           filled_avg_price=Decimal("0.50"), filled_qty=Decimal(str(qty)),
                           submitted_at=datetime.now(UTC), raw_status="filled")

    async def leg_waiter(oid, *, timeout_s):
        if str(oid).startswith("lo_"):
            return _fake_fill("0.50")
        return await waiter(oid, timeout_s=timeout_s)  # MLEG stays `new`

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=leg_waiter, canceller=canceller,
        single_leg_closer=single_leg_closer, stock_fetcher=_stock_fetcher("505"),
        force_close=True,  # SPY 505 = at the short call → not expire-inside → closes
    )
    # Still cancels the abandoned `new` order (the #126 fix) — then legs out single-leg
    # rather than abandoning it (the 2026-09-16 improvement).
    assert cancelled == ["stuck-new-1"]
    assert results[0]["status"] == "assignment_closed"
    assert len(legout) == 2


# ----------------- marketable force-close -----------------


async def test_force_close_submits_marketable_limit(session_factory):
    """Force-close caps the submitted limit at the wing width (intrinsic max cost
    to close a defined-risk spread) so the order always crosses and can't rest
    unfilled — the failure that stranded condor #97 to a full expiry loss."""
    _ic_trade(session_factory)  # wing_width 5
    chain = _chain_at_debit(Decimal("1.00"))  # fair exit debit ~ $100/ct

    async def chain_fetcher(*_a, **_k):
        return chain

    captured: dict = {}

    async def submitter(**kw):
        captured.update(kw)
        return OrderResult(
            order_id="c1", status="new", filled_avg_price=None,
            filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="new",
        )

    async def waiter(_id, *, timeout_s):
        return _fake_fill("1.00")  # fills at the true (cheap) price, not the cap

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, force_close=True,
    )
    assert "force" in results[0]["reason"]
    # wing 5 × 100 = $500/ct, well above the ~$100 fair debit → marketable cap used.
    assert captured["limit_debit_per_contract"] == Decimal("500.00")


async def test_stop_loss_submits_marketable(session_factory):
    """Option A (2026-07-31): the 1.5× stop now closes MARKETABLY (limit capped at
    the wing width), like the 15:50 force-close — so the stop actually fills instead
    of resting at a fair-value limit and letting the loss ride to full defined risk."""
    _ic_trade(session_factory)  # wing 5 → marketable cap $500
    chain = _chain_at_debit(Decimal("2.60"))  # $260/ct → breaches the 1.5x stop

    async def chain_fetcher(*_a, **_k):
        return chain

    captured: dict = {}

    async def submitter(**kw):
        captured.update(kw)
        return OrderResult(
            order_id="c1", status="new", filled_avg_price=None,
            filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="new",
        )

    async def waiter(_id, *, timeout_s):
        return _fake_fill("2.65")  # actual fill at the true price, not the $500 cap

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, force_close=False,
    )
    assert results[0]["reason"] == "stop_loss_1.5x"
    # marketable: max($260 fair debit, $500 wing cap) = $500 → order always crosses
    assert captured["limit_debit_per_contract"] == Decimal("500.00")


async def test_daily_loss_cap_force_closes_marketably(session_factory, monkeypatch):
    """Option B: a per-contract loss ≥ condor_daily_loss_limit_pct × pool ÷ qty
    force-closes marketably with reason 'daily_loss_cap'. Uses a debit high enough
    to clear the daily cap ($3,750/pool ÷ qty) — verifies the hard-floor path."""
    # Patch via em.get_settings() — the reference the exit monitor actually reads —
    # so the config-reload pollution from test_config can't swap it out from under us.
    _s = em.get_settings()
    monkeypatch.setattr(_s, "trading_capital_usd", Decimal("25000"))
    monkeypatch.setattr(_s, "condor_daily_loss_limit_pct", Decimal("0.15"))
    # qty 1 → per-ct cap = $3,750; a $400/ct debit (credit $80) = $320 loss < cap,
    # but we need loss ≥ $3,750 which is impossible at qty 1 with a $5 wing ($500 max).
    # So seed a larger position: qty 30 → per-ct cap = $3,750/30 = $125/ct.
    _ic_trade(session_factory, qty=30, credit="80.00")
    chain = _chain_at_debit(Decimal("2.10"))  # $210/ct debit → loss $130/ct ≥ $125 cap

    async def chain_fetcher(*_a, **_k):
        return chain

    captured: dict = {}
    async def submitter(**kw):
        captured.update(kw)
        return OrderResult(
            order_id="c1", status="new", filled_avg_price=None,
            filled_qty=Decimal("0"), submitted_at=datetime.now(UTC), raw_status="new",
        )
    async def waiter(_id, *, timeout_s):
        return _fake_fill("2.10")

    results = await run_exit_monitor(
        session_factory=session_factory, chain_fetcher=chain_fetcher,
        submitter=submitter, waiter=waiter, force_close=False,
    )
    assert results[0]["reason"] == "daily_loss_cap"
    assert captured["limit_debit_per_contract"] == Decimal("500.00")  # marketable


async def test_stop_debounce_restarts_after_the_debit_recovers(session_factory, monkeypatch):
    """#208 (2026-11-16): SPY touched the short, recovered (debit back under the
    trigger), then re-breached 70 min later — and the stop fired at once on the
    first touch's clock (held_seconds=4185). A recovery must restart the 180s."""
    s = em.get_settings()
    monkeypatch.setattr(s, "condor_distance_aware_stop", True)
    monkeypatch.setattr(s, "condor_stop_persist_seconds", 180)
    trade_id = _ic_trade(session_factory)
    t0 = datetime(2026, 11, 16, 18, 35, tzinfo=UTC)

    async def submitter(**_):
        raise AssertionError("must NOT close: the re-breach has not held 180s")

    async def sweep(debit, spot, sec):
        async def chain_fetcher(*_a, **_k):
            return _chain_at_debit(Decimal(debit))
        return (await run_exit_monitor(
            session_factory=session_factory, chain_fetcher=chain_fetcher,
            submitter=submitter, waiter=submitter, stock_fetcher=_stock_fetcher(spot),
            force_close=False, now=t0 + timedelta(seconds=sec),
        ))[0]

    assert (await sweep("2.60", "505", 0))["status"] == "stop_suppressed_inside"   # timer starts
    assert (await sweep("1.00", "500", 60))["status"] == "hold"                     # recovered
    with session_factory() as sess:
        assert "stop_armed_since" not in (sess.get(Trade, trade_id).extra or {})
    # re-breach 240s after the first touch: the old clock would say 240 >= 180 → fire
    assert (await sweep("2.60", "505", 240))["status"] == "stop_suppressed_inside"
