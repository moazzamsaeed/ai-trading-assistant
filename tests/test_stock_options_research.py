"""Plan simulator + anonymize/map-back used to evaluate and train the model."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta

import pytest

from agents.stock_options import brain, research
from agents.stock_options.sim import entry_fill, simulate_plan
from trademaster.timeutils import ET

DAY = date(2026, 5, 4)            # Monday
EXP = date(2026, 5, 6)
SESS = {DAY: time(16), date(2026, 5, 5): time(16), EXP: time(16)}
T0 = datetime.combine(DAY, time(10, 2), ET)


def at(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), ET)


def plan(stop=None, tgt=None, te=None):
    return {"stop": stop or {"type": "none", "value": None},
            "take_profit": tgt or {"type": "none", "value": None},
            "time_exit": te, "review_minutes": 30}


def sim(**kw):
    base = dict(right="call", strike=100.0, expiry=EXP, t0=T0, limit=2.10, mid0=2.0,
                spread=0.10, plan=plan(), opt_path=[], stock_path=[], sessions=SESS)
    return simulate_plan(**{**base, **kw})


def test_entry_fill_rules():
    assert entry_fill(2.2, 2.0, 2.1) == 2.1        # at/above the ask → the ask
    assert entry_fill(2.05, 2.0, 2.1) == 2.05      # between mid and ask → the limit
    assert entry_fill(1.9, 2.0, 2.1) is None       # below the mid → no fill
    assert entry_fill(None, 2.0, 2.1) == 2.0       # no limit → the mid, like the engine


def test_option_pct_stop_exits_at_the_bid_on_a_5_minute_check():
    path = [(at(DAY, 10, 13), 1.5), (at(DAY, 10, 14), 1.0)]
    r = sim(plan=plan(stop={"type": "option_pct", "value": -40}), opt_path=path)
    assert r.filled and r.fill == 2.1
    assert r.exit_time == at(DAY, 10, 15)          # first sweep after the drop
    assert r.exit_px == pytest.approx(1.0 * 0.95)
    assert r.pnl_pct == pytest.approx(0.95 / 2.1 - 1)
    assert r.exit.startswith("plan stop")


def test_underlying_stop_for_a_put_fires_when_the_stock_rises():
    stock = [(at(DAY, 10, 5), 99.0), (at(DAY, 11, 0), 101.5)]
    r = sim(right="put", plan=plan(stop={"type": "underlying_price", "value": 101}),
            opt_path=[(at(DAY, 10, 59), 1.2)], stock_path=stock)
    assert r.exit_time == at(DAY, 11, 0) and "stock" in r.exit


def test_time_exit_on_a_later_day():
    path = [(at(date(2026, 5, 5), 9, 50), 3.0)]
    r = sim(plan=plan(te="2026-05-05 10:00"), opt_path=path)
    assert r.exit_time == at(date(2026, 5, 5), 10, 0)
    assert r.pnl_pct == pytest.approx(3.0 * 0.95 / 2.1 - 1)


def test_expiry_close_uses_intrinsic_when_the_contract_stopped_printing():
    stock = [(at(EXP, 15, 40), 103.0)]
    r = sim(opt_path=[(at(DAY, 11, 0), 2.5)], stock_path=stock)
    assert r.exit == "expiry_close" and r.exit_time == at(EXP, 15, 45)
    assert r.exit_px == pytest.approx(3.0 * 0.95)   # intrinsic, sold at the bid


def test_worthless_expiry_is_a_total_loss():
    r = sim(opt_path=[(at(DAY, 11, 0), 0.4)], stock_path=[(at(EXP, 15, 40), 95.0)])
    assert r.pnl_pct == pytest.approx(-1.0)


def test_half_day_expiry_sells_15_minutes_before_the_early_close():
    sess = {**SESS, EXP: time(13)}
    r = sim(opt_path=[(at(EXP, 12, 44), 2.4)], sessions=sess)
    assert r.exit_time == at(EXP, 12, 45)


def test_calendar_that_ends_before_expiry_is_invalid():
    r = sim(sessions={DAY: time(16)}, opt_path=[(at(DAY, 11, 0), 2.4)])
    assert r.exit == "data_end" and not r.valid


def test_unfilled_limit():
    r = sim(limit=1.5)
    assert not r.filled and r.pnl_pct == 0


# ----------------------------------------------------------------- anonymize


SNAP = {
    "ticker": "MSFT", "time_et": "2026-05-04 10:02", "price": 400.0, "minutes_to_close": 358,
    "news_24h": [{"headline": "Microsoft does a thing"}],
    "intraday_5m": {"vwap": 398.0, "rsi9": 55.0, "pct_from_vwap": 0.5},
    "daily": {"sma20": 390.0, "ret_5d_pct": 1.2},
    "price_action": {
        "candles_5m": [["09:55", 399.0, 401.0, 398.0, 400.0, 1000]],
        "candles_daily": [["2026-05-01", 390.0, 395.0, 388.0, 394.0, 5000]],
        "prev_day": {"open": 390.0, "high": 395.0, "low": 388.0, "close": 394.0},
        "resistance": [{"level": 410.0, "touches": 3, "dist_pct": 2.5}],
        "opening_range_15m": [398.0, 402.0],
    },
    "option_menu": [{"expiry": "2026-05-06", "dte": 2, "atm_iv_pct": 30.0, "implied_move": 8.0,
                     "calls": [[400.0, 4.0, 4.4, 0.3, 0.52], [405.0, 2.0, 2.2, 0.3, 0.35]],
                     "puts": [[395.0, 3.0, 3.3, 0.3, -0.4]]}],
}


def test_anonymize_hides_identity_scales_prices_and_shifts_dates():
    a, acct, scale = research.anonymize(SNAP, {"pool_value_usd": 10000.0, "open_positions": []})
    assert scale == 0.25 and a["price"] == 100.0
    assert a["ticker"] == "STOCK" and a["news_24h"] == []
    assert "Microsoft" not in json.dumps(a) and "MSFT" not in json.dumps(a)
    assert a["time_et"] == "2033-05-02 10:02"            # +365 weeks, still a Monday
    assert date(2033, 5, 2).weekday() == DAY.weekday()
    assert a["price_action"]["candles_daily"][0][0] == "2033-04-29"
    assert a["price_action"]["candles_5m"][0] == ["09:55", 99.75, 100.25, 99.5, 100.0, 1000]
    assert a["price_action"]["resistance"][0] == {"level": 102.5, "touches": 3, "dist_pct": 2.5}
    assert a["price_action"]["opening_range_15m"] == [99.5, 100.5]
    assert a["intraday_5m"]["rsi9"] == 55.0 and a["daily"]["ret_5d_pct"] == 1.2
    assert a["option_menu"][0]["expiry"] == "2033-05-04"
    assert a["option_menu"][0]["calls"][1] == [101.25, 0.5, 0.55, 0.3, 0.35]
    assert acct["pool_value_usd"] == 2500.0               # sizing means the same
    assert SNAP["ticker"] == "MSFT"                       # raw snapshot untouched


def test_map_back_turns_the_anon_answer_into_the_real_contract():
    a, acct, scale = research.anonymize(SNAP, {"available_cash_usd": 10000.0})
    reply = json.dumps({
        "action": "BUY", "right": "call", "expiry": "2033-05-04", "strike": 101.25,
        "quantity": 3, "limit_price": 0.55,
        "exit_plan": {"stop": {"type": "underlying_price", "value": 99.0},
                      "take_profit": {"type": "option_pct", "value": 80},
                      "time_exit": "2033-05-04 14:00", "review_minutes": 30}})
    d = brain.parse_entry(reply, menu=a["option_menu"], cash=acct["available_cash_usd"],
                          ticker="STOCK")
    assert d.action == "BUY" and not d.rejected
    c = research.map_back(d, raw_menu=SNAP["option_menu"], anon_menu=a["option_menu"],
                          scale=scale, ticker="MSFT")
    assert c["occ"] == "MSFT260506C00405000"
    assert (c["strike"], c["expiry"], c["qty"]) == (405.0, EXP, 3)
    assert c["limit"] == pytest.approx(2.2) and c["mid"] == pytest.approx(2.1)
    assert c["plan"]["stop"] == {"type": "underlying_price", "value": 396.0}
    assert c["plan"]["take_profit"]["value"] == 80
    assert c["plan"]["time_exit"] == "2026-05-06 14:00"


def test_splits_are_disjoint_with_gaps():
    assert research.split_of(date(2026, 3, 31)) == "train"
    assert research.split_of(date(2026, 4, 7)) is None
    assert research.split_of(date(2026, 7, 31)) == "tune"
    assert research.split_of(date(2026, 8, 5)) is None
    assert research.split_of(date(2026, 12, 1)) == "test"


def test_spread_lookup_falls_back():
    table = {"QQQ": {"0-1": 0.014, "all": 0.012}}
    assert research.spread_for(table, "QQQ", 0) == 0.014
    assert research.spread_for(table, "QQQ", 30) == 0.012
    assert research.spread_for(table, "MU", 3) == research.DEFAULT_SPREAD


def test_fake_dates_stay_in_the_future():
    assert research.fake_now(datetime(2024, 2, 1, tzinfo=UTC)).year >= 2031
    assert research.DATE_SHIFT % timedelta(weeks=1) == timedelta(0)
