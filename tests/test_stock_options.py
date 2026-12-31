"""Stock-options engine (autonomous model): parsing of the model's full trade plan,
mechanical-only validation, plan triggers, partial sells, the expiry-day rule,
snapshot price action, anonymization, and the loop end-to-end with fakes."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agents.stock_options import STRATEGIES, brain
from agents.stock_options import engine as eng
from agents.stock_options.snapshot import option_menu, price_action, swing_levels
from integrations.alpaca_client import Bar, OptionQuote
from trademaster.db import Base, Trade, make_engine, make_session_factory
from trademaster.llm.local_client import strip_thinking
from trademaster.timeutils import ET

NOW = datetime(2026, 12, 31, 11, 2, tzinfo=ET).astimezone(UTC)
TODAY = date(2026, 12, 31)
EXP = TODAY + timedelta(days=9)


@pytest.fixture
def sf():
    e = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(e)
    return make_session_factory(e)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from trademaster.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "local_llm_model", "test-model")
    monkeypatch.setattr(s, "local_llm_base_url", "http://spark:8000/v1")
    monkeypatch.setattr(s, "stock_options_capital_usd", Decimal("10000"))


def q(right, strike, exp, bid, ask, delta, und="NVDA"):
    return OptionQuote(
        occ_symbol=f"{und}{exp:%y%m%d}{right[0].upper()}{int(strike * 1000):08d}",
        underlying=und, strike=Decimal(str(strike)), expiry=exp, option_type=right,
        bid=Decimal(str(bid)), ask=Decimal(str(ask)),
        mid=(Decimal(str(bid)) + Decimal(str(ask))) / 2, delta=Decimal(str(delta)),
        gamma=None, theta=None, vega=None, implied_volatility=Decimal("0.45"))


MENU = [{"expiry": EXP.isoformat(), "dte": 9,
         "calls": [[190.0, 2.40, 2.50, 0.45, 0.44]], "puts": [[180.0, 2.00, 2.10, 0.47, -0.45]]}]
BUY = {"action": "BUY", "right": "call", "expiry": EXP.isoformat(), "strike": 190,
       "quantity": 5, "limit_price": 2.48, "confidence": 0.7,
       "price_action_read": "higher lows above the opening range", "thesis": "breakout",
       "exit_plan": {"stop": {"type": "underlying_price", "value": 181},
                     "take_profit": {"type": "option_pct", "value": 90},
                     "time_exit": None, "review_minutes": 20}}


# ----------------------------------------------------------------- model replies

def test_parse_full_plan_on_menu():
    d = brain.parse_entry(json.dumps(BUY), menu=MENU, cash=10000, ticker="NVDA")
    assert d.action == "BUY" and d.rejected is None and d.quantity == 5
    assert d.occ_symbol == f"NVDA{EXP:%y%m%d}C00190000"
    assert d.exit_plan["stop"] == {"type": "underlying_price", "value": 181.0}
    assert d.exit_plan["review_minutes"] == 20


def test_off_menu_contract_is_rejected():
    bad = {**BUY, "strike": 200}
    d = brain.parse_entry(json.dumps(bad), menu=MENU, cash=10000, ticker="NVDA")
    assert d.action == "NO_TRADE" and "not on the option menu" in d.rejected


def test_quantity_cut_only_to_what_the_pool_can_pay():
    big = {**BUY, "quantity": 500}
    d = brain.parse_entry(json.dumps(big), menu=MENU, cash=1000, ticker="NVDA")
    assert d.action == "BUY" and d.quantity == 4 and "500 → 4" in d.adjusted   # $248/ct
    broke = brain.parse_entry(json.dumps(BUY), menu=MENU, cash=100, ticker="NVDA")
    assert broke.action == "NO_TRADE" and "exceeds available cash" in broke.rejected


def test_no_trade_and_junk():
    nt = brain.parse_entry('{"action":"NO_TRADE","thesis":"no edge"}', menu=MENU, cash=1e4,
                           ticker="NVDA")
    assert nt.action == "NO_TRADE" and nt.rejected is None
    raw = strip_thinking("<think>{not json}</think>```json\n" + json.dumps(BUY) + "\n```")
    assert brain.parse_entry(raw, menu=MENU, cash=1e4, ticker="NVDA").action == "BUY"
    junk = brain.parse_entry("buy it", menu=MENU, cash=1e4, ticker="NVDA")
    assert junk.rejected == "no JSON in model reply"


def test_review_parsing():
    r = brain.parse_review('{"decision":"SELL","quantity":2,"reason":"lost VWAP"}')
    assert r.decision == "SELL" and r.quantity == 2
    u = brain.parse_review('{"decision":"UPDATE_PLAN","exit_plan":{"stop":{"type":"option_pct",'
                           '"value":-20},"review_minutes":5},"reason":"trail"}')
    assert u.exit_plan["stop"]["value"] == -20 and u.exit_plan["review_minutes"] == 15
    assert brain.parse_review("garbage").decision == "HOLD"


# ----------------------------------------------------------------- plan triggers

@pytest.mark.parametrize("plan,right,value,spot,expect", [
    ({"stop": {"type": "option_pct", "value": -35}}, "call", "1.60", 186, "plan stop"),
    ({"take_profit": {"type": "option_pct", "value": 80}}, "call", "4.60", 186, "plan target"),
    ({"stop": {"type": "underlying_price", "value": 181}}, "call", "2.40", 180.5, "plan stop"),
    ({"stop": {"type": "underlying_price", "value": 191}}, "put", "2.40", 191.2, "plan stop"),
    ({"take_profit": {"type": "underlying_price", "value": 175}}, "put", "3", 174.9,
     "plan target"),
    ({"time_exit": "2026-12-31 10:59"}, "call", "2.50", 186, "plan time exit"),
    ({"stop": {"type": "underlying_price", "value": 181}}, "call", "2.50", 186, None),
])
def test_plan_trigger(plan, right, value, spot, expect):
    r = eng.plan_trigger(plan=plan, right=right, entry=Decimal("2.50"), value=Decimal(value),
                         spot=spot, now=NOW)
    assert (r is None) if expect is None else r.startswith(expect)


# ----------------------------------------------------------------- snapshot pieces

def _bar(ts, o, h, lo, c, v=1000):
    return Bar(timestamp=ts, open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(lo)),
               close=Decimal(str(c)), volume=v, vwap=None)


def test_swing_levels_find_support_and_resistance():
    t0 = datetime(2026, 9, 1, 20, tzinfo=UTC)
    highs = [100, 101, 102, 110, 102, 101, 100, 99, 98, 97, 96, 95, 96]
    bars = [_bar(t0 + timedelta(days=i), h - 1, h, h - 3, h - 1) for i, h in enumerate(highs)]
    lv = swing_levels(bars, 100.0, 2.0)
    assert lv["resistance"][0]["level"] == 110.0 and lv["resistance"][0]["dist_atr"] == 5.0


def test_price_action_has_candles_levels_structure_rs():
    t0 = datetime(2026, 12, 31, 14, 30, tzinfo=UTC)
    today = [_bar(t0 + timedelta(minutes=5 * i), 100 + i, 101 + i, 99 + i, 100.5 + i)
             for i in range(8)]
    daily = [_bar(datetime(2026, 9, 1, 20, tzinfo=UTC) + timedelta(days=i), 90, 95, 85, 92 + i % 3)
             for i in range(60)]
    pa = price_action(today, today, daily, 107.5,
                      benchmark={"price": 600, "closes": [590] * 30, "day_change_pct": 0.5})
    assert len(pa["candles_5m"]) == 8 and len(pa["candles_daily"]) == 20
    assert pa["levels"]["opening_range_15m"] == [99.0, 103.0]
    assert pa["structure_last_hour"]["higher_highs"] == 7
    assert "vs_spy_today_pct" in pa["relative_strength"]


def test_option_menu_groups_expiries():
    chain = [q("call", 190, EXP, 2.4, 2.5, 0.44), q("put", 180, EXP, 2.0, 2.1, -0.45),
             q("call", 190, TODAY, 0.5, 0.6, 0.2)]
    m = option_menu(chain, 186.0, NOW)
    assert [e["dte"] for e in m] == [0, 9] and m[1]["calls"][0][:3] == [190.0, 2.4, 2.5]


def test_anonymize_hides_identity_keeps_shape():
    from scripts.build_stock_options_dataset import anonymize
    snap = {"ticker": "NVDA", "time_et": "2026-12-31 11:02", "price": 200.0,
            "news_24h": ["NVIDIA beats"], "price_action": {
                "candles_5m": [["10:55", 198, 202, 196, 200, 5000]],
                "candles_daily": [["2026-12-30", 190, 210, 180, 195, 9]],
                "levels": {"session_high": 202, "opening_range_15m": [196, 202],
                           "support": [{"level": 190, "dist_pct": -5.0, "touches": 3}]}},
            "option_menu": [{"expiry": "2027-01-08", "dte": 8, "implied_move": 10,
                             "calls": [[200, 4.0, 4.2, 0.5, 0.5]], "puts": []}]}
    a = anonymize(snap)
    s = json.dumps(a)
    assert "NVDA" not in s and "NVIDIA" not in s and "2026" not in s and "2027" not in s
    assert a["price"] == 100.0 and a["price_action"]["candles_5m"][0][2] == 101.0
    assert a["price_action"]["levels"]["support"][0]["level"] == 95.0
    assert a["option_menu"][0]["calls"][0][:3] == [100.0, 2.0, 2.1]
    assert a["price_action"]["candles_daily"][0][0] == "D-1"


# ----------------------------------------------------------------- end to end

def _bars():
    t0 = datetime(2026, 12, 31, 9, 30, tzinfo=ET).astimezone(UTC)
    return [_bar(t0 + timedelta(minutes=5 * i), 186, 186.5, 185.5, 186) for i in range(18)]


def _daily():
    t0 = datetime(2026, 1, 2, 16, 0, tzinfo=ET).astimezone(UTC)
    return [_bar(t0 + timedelta(days=i), 180, 182, 178, 180 + i * 0.01, 10**6)
            for i in range(300)]


def _deps(sf, tmp_path, *, replies, orders, option_bid="2.40", spot="186", positions=()):
    chain = [q("call", 190, EXP, 2.40, 2.50, 0.44), q("put", 180, EXP, 2.00, 2.10, -0.45)]
    replies = list(replies)

    async def llm(prompt, *, system):
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    async def chain_fetcher(*a, **k):
        return chain

    async def stock_quote(sym):
        return SimpleNamespace(mid=Decimal(spot), bid=Decimal(spot), ask=Decimal(spot))

    async def bars(*a, **k):
        return _bars()

    async def daily(*a, **k):
        return _daily()

    async def news(*a, **k):
        return []

    async def submit_limit(**k):
        orders.append(k)
        return SimpleNamespace(order_id=f"o{len(orders)}")

    async def wait(oid, timeout_s=0):
        o = orders[-1]
        return SimpleNamespace(status="filled", filled_qty=o["qty"],
                               filled_avg_price=o["limit_price"])

    async def cancel(oid):
        return None

    async def quote_fetcher(occ):
        b = Decimal(option_bid)
        return q("call", 190, EXP, b, b + Decimal("0.10"), 0.40)

    async def broker_positions():
        return list(positions)

    return eng.Deps(positions=broker_positions, llm=llm, llm_ready=lambda: True,
                    chain_fetcher=chain_fetcher,
                    quote_fetcher=quote_fetcher, stock_quote=stock_quote,
                    bars_fetcher=bars, daily_fetcher=daily, news_fetcher=news,
                    submit_limit=submit_limit, wait=wait, cancel=cancel,
                    tickers=lambda: ["NVDA"], session_factory=sf,
                    decisions_log=tmp_path / "d.jsonl", record_quotes=False)


async def _open(sf, tmp_path, orders):
    deps = _deps(sf, tmp_path, replies=[json.dumps(BUY)], orders=orders)
    res = await eng.run_entry_scan(now=NOW, deps=deps)
    assert res[0]["status"] == "opened"
    return res[0]["trade_id"]


async def test_entry_uses_the_models_own_choices(sf, tmp_path):
    orders, posted = [], []

    async def poster(t):
        posted.append(t)

    deps = _deps(sf, tmp_path, replies=[json.dumps(BUY)], orders=orders)
    res = await eng.run_entry_scan(now=NOW, deps=deps, poster=poster)
    assert res[0]["status"] == "opened"
    assert orders[0]["qty"] == 5 and orders[0]["limit_price"] == Decimal("2.48")
    with sf() as s:
        t = s.query(Trade).one()
        assert t.strategy in STRATEGIES and t.extra["exit_plan"]["review_minutes"] == 20
    assert "BUY 5× NVDA $190 CALL" in posted[0] and "stop stock at 181" in posted[0]
    rec = json.loads((tmp_path / "d.jsonl").read_text().splitlines()[0])
    assert rec["account"]["available_cash_usd"] == 10000 and rec["snapshot"]["option_menu"]


async def test_plan_stop_sells_everything(sf, tmp_path):
    orders = []
    await _open(sf, tmp_path, orders)
    deps = _deps(sf, tmp_path, replies=[], orders=orders, spot="180")   # through 181
    out = await eng.run_exit_sweep(now=NOW + timedelta(minutes=5), deps=deps)
    assert out[0]["status"] == "closed" and out[0]["reason"].startswith("plan stop")
    with sf() as s:
        assert s.query(Trade).one().closed_at is not None


async def test_review_due_partial_sell_splits_the_row(sf, tmp_path):
    orders = []
    tid = await _open(sf, tmp_path, orders)
    sell2 = '{"decision":"SELL","quantity":2,"limit_price":2.6,"reason":"take some"}'
    deps = _deps(sf, tmp_path, replies=[sell2], orders=orders, option_bid="2.60")
    early = await eng.run_exit_sweep(now=NOW + timedelta(minutes=10), deps=deps)
    assert early[0]["status"] == "held"                       # review every 20 min
    out = await eng.run_exit_sweep(now=NOW + timedelta(minutes=25), deps=deps)
    assert out[0]["status"] == "partial"
    with sf() as s:
        rows = {r.id: r for r in s.query(Trade).all()}
        assert int(rows[tid].qty) == 3 and rows[tid].closed_at is None
        part = rows[out[0]["closed_row"]]
        assert int(part.qty) == 2 and part.realized_pnl_usd == Decimal("24.0000")


async def test_update_plan_is_stored(sf, tmp_path):
    orders = []
    tid = await _open(sf, tmp_path, orders)
    upd = ('{"decision":"UPDATE_PLAN","exit_plan":{"stop":{"type":"option_pct","value":-15},'
           '"review_minutes":30},"reason":"trail up"}')
    deps = _deps(sf, tmp_path, replies=[upd], orders=orders)
    posted = []

    async def poster(text):
        posted.append(text)

    out = await eng.run_exit_sweep(now=NOW + timedelta(minutes=25), deps=deps, poster=poster)
    assert out[0]["status"] == "update_plan"
    assert posted == []            # Discord only hears about trades opened and closed
    with sf() as s:
        ex = s.get(Trade, tid).extra
        assert ex["exit_plan"]["stop"] == {"type": "option_pct", "value": -15.0}
        assert len(ex["plan_history"]) == 2


async def test_expiry_day_close_is_forced(sf, tmp_path):
    orders = []
    await _open(sf, tmp_path, orders)
    late = datetime(EXP.year, EXP.month, EXP.day, 15, 46, tzinfo=ET)
    deps = _deps(sf, tmp_path, replies=[], orders=orders)
    out = await eng.run_exit_sweep(now=late.astimezone(UTC), deps=deps)
    assert out[0]["reason"] == "expiry-day close"


async def test_model_down_means_no_trade(sf, tmp_path):
    orders = []
    deps = _deps(sf, tmp_path, replies=[ConnectionError("spark offline")], orders=orders)
    res = await eng.run_entry_scan(now=NOW, deps=deps)
    assert res[0]["status"] == "model_error" and orders == []


async def test_not_configured_or_outside_window(sf, tmp_path):
    deps = _deps(sf, tmp_path, replies=[], orders=[])
    deps.llm_ready = lambda: False
    assert (await eng.run_entry_scan(now=NOW, deps=deps))[0]["status"] == "model_not_configured"
    deps.llm_ready = lambda: True
    late = datetime(2026, 12, 31, 15, 50, tzinfo=ET).astimezone(UTC)
    assert (await eng.run_entry_scan(now=late, deps=deps))[0]["status"] == "outside_entry_window"


def test_quote_log_roundtrip(tmp_path):
    from agents.stock_options import quote_log
    chain = [q("call", 190, EXP, 2.40, 2.50, 0.44)]
    assert quote_log.record_chain("NVDA", 186.0, chain, now=NOW, root=tmp_path) == 1
    recs = list(quote_log.read_day("2026-12-31", root=tmp_path))
    assert len(recs) == 1 and recs[0]["q"][0][1:3] == [2.4, 2.5]
    assert quote_log.record_chain("NVDA", 186.0, [], now=NOW, root=tmp_path) == 0


def test_bars_use_full_volume_feed():
    d = eng.Deps()
    assert d.bars_fetcher.keywords == {"feed": "sip"}
    assert d.daily_fetcher.keywords == {"feed": "sip"}


def test_swing_levels_merge_nearby_pivots_into_one_zone():
    t0 = datetime(2026, 9, 1, 20, tzinfo=UTC)
    # two separate swing highs at ~110 (110.0 and 110.3), a sideways stretch, a low at 90
    highs = [100, 101, 102, 110, 102, 101, 100, 101, 102, 110.3, 102, 101, 100,
             96, 95, 94, 93, 94, 95, 96, 100]
    bars = [_bar(t0 + timedelta(days=i), h - 1, h, h - 3, h - 1) for i, h in enumerate(highs)]
    lv = swing_levels(bars, 100.0, 2.0)
    r = lv["resistance"][0]
    assert r["touches"] == 2 and r["level"] == 110.15        # one zone, two reversals
    assert r["last_test_days_ago"] == 11
    assert len([x for x in lv["resistance"] if 109 < x["level"] < 111]) == 1
    assert [x["level"] for x in lv["support"]] == [97.0, 90.0]     # nearest first


# ----------------------------------------------------------------- broker failures


async def test_wait_timeout_still_cancels_and_records_a_late_fill(sf, tmp_path, monkeypatch):
    """12-31: a 5 s read timeout inside the wait skipped the cancel; the order filled
    21 minutes later and nothing tracked it."""
    monkeypatch.setattr(eng.asyncio, "sleep", _no_sleep)
    orders, cancelled = [], []
    deps = _deps(sf, tmp_path, replies=[json.dumps(BUY)], orders=orders)
    calls = {"n": 0}

    async def flaky_wait(oid, timeout_s=0):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("Read timed out. (read timeout=5.0)")
        o = orders[-1]
        return SimpleNamespace(status="filled", filled_qty=o["qty"],
                               filled_avg_price=o["limit_price"])

    async def cancel(oid):
        cancelled.append(oid)

    deps.wait, deps.cancel = flaky_wait, cancel
    res = await eng.run_entry_scan(now=NOW, deps=deps)
    assert cancelled == ["o1"]
    assert res[0]["status"] == "opened"           # the fill is recorded, not lost


async def _no_sleep(*_a, **_k):
    return None


async def test_one_stock_failing_does_not_stop_the_rest(sf, tmp_path, monkeypatch):
    monkeypatch.setattr(eng.asyncio, "sleep", _no_sleep)
    orders = []
    deps = _deps(sf, tmp_path, replies=[json.dumps(BUY), json.dumps(BUY)], orders=orders)
    deps.tickers = lambda: ["NVDA", "MSFT"]

    async def wait(oid, timeout_s=0):
        if oid == "o1":
            raise TimeoutError("broker down")
        o = orders[-1]
        return SimpleNamespace(status="filled", filled_qty=o["qty"],
                               filled_avg_price=o["limit_price"])

    deps.wait = wait
    res = await eng.run_entry_scan(now=NOW, deps=deps)
    assert [r["status"] for r in res] == ["act_failed", "opened"]


def _pos(sym, qty=5, px="0.98"):
    return SimpleNamespace(symbol=sym, qty=Decimal(qty), avg_entry_price=Decimal(px),
                           asset_class="AssetClass.US_OPTION")


async def test_untracked_position_is_adopted_on_the_second_sweep(sf, tmp_path):
    eng._untracked_since.clear()
    orphan = _pos("NVDA261231P00134000")
    other = _pos("SPY261231P00600000")          # not a watchlist stock: never touched
    deps = _deps(sf, tmp_path, replies=[], orders=[], positions=[orphan, other])
    logs = []

    async def log_poster(t):
        logs.append(t)

    first = await eng.adopt_orphans(now=NOW, deps=deps, log_poster=log_poster)
    assert first == []                           # could be an entry still being recorded
    later = await eng.adopt_orphans(now=NOW + timedelta(minutes=5), deps=deps,
                                    log_poster=log_poster)
    assert len(later) == 1 and "adopted" in logs[0]
    with sf() as s:
        t = s.get(Trade, later[0]["trade_id"])
        assert t.strategy == "stock_opt_put" and int(t.qty) == 5
        assert t.extra["expiry"] == "2026-12-31" and t.extra["strike"] == 134.0
    again = await eng.adopt_orphans(now=NOW + timedelta(minutes=10), deps=deps)
    assert again == []                           # now tracked


async def test_tracked_positions_are_left_alone(sf, tmp_path):
    eng._untracked_since.clear()
    orders = []
    tid = await _open(sf, tmp_path, orders)
    with sf() as s:
        sym = s.get(Trade, tid).symbol
    deps = _deps(sf, tmp_path, replies=[], orders=orders, positions=[_pos(sym)])
    await eng.adopt_orphans(now=NOW, deps=deps)
    assert await eng.adopt_orphans(now=NOW + timedelta(minutes=5), deps=deps) == []
