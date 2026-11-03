"""Alpaca client wrapper tests with mocked SDK.

Covers the news endpoint and the trading-side wrappers (account,
positions, cancel/close) used by the risk manager and the kill switch.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from integrations import alpaca_client


async def test_get_recent_news_parses_articles(monkeypatch):
    raw_items = [
        SimpleNamespace(
            headline="SPY hits new ATH",
            summary="The S&P 500 ETF reached a new high.",
            url="https://example.com/1",
            created_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
            symbols=["SPY"],
            source="alpaca",
        ),
        SimpleNamespace(
            headline="Macro print weighs on QQQ",
            summary="CPI came in hot.",
            url="https://example.com/2",
            created_at=datetime(2026, 5, 10, 11, 0, tzinfo=UTC),
            symbols=["QQQ"],
            source="alpaca",
        ),
    ]

    class FakeClient:
        def __init__(self, **_):
            pass

        def get_news(self, _req):
            return SimpleNamespace(news=raw_items)

    monkeypatch.setattr(alpaca_client, "_client", lambda: FakeClient())

    articles = await alpaca_client.get_recent_news(("SPY", "QQQ"))
    assert len(articles) == 2
    assert articles[0].headline == "SPY hits new ATH"
    assert articles[0].symbols == ("SPY",)
    assert articles[1].source == "alpaca"


async def test_get_recent_news_handles_empty(monkeypatch):
    class FakeClient:
        def __init__(self, **_):
            pass

        def get_news(self, _req):
            return SimpleNamespace(news=[])

    monkeypatch.setattr(alpaca_client, "_client", lambda: FakeClient())

    articles = await alpaca_client.get_recent_news()
    assert articles == []


async def test_get_recent_news_retries_then_succeeds(monkeypatch):
    """A transient fetch failure (e.g. the data.alpaca.markets read timeout) is
    retried, and a later success returns the articles."""
    monkeypatch.setattr(alpaca_client, "NEWS_FETCH_BACKOFF_S", 0.0)
    calls = {"n": 0}
    good = [
        SimpleNamespace(
            headline="ok", summary="s", url="u",
            created_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
            symbols=["SPY"], source="alpaca",
        )
    ]

    class FlakyClient:
        def __init__(self, **_):
            pass

        def get_news(self, _req):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("read timed out")
            return SimpleNamespace(news=good)

    monkeypatch.setattr(alpaca_client, "_client", lambda: FlakyClient())

    articles = await alpaca_client.get_recent_news(("SPY",))
    assert calls["n"] == 2  # first attempt failed, retry succeeded
    assert len(articles) == 1 and articles[0].headline == "ok"


async def test_get_recent_news_returns_empty_on_persistent_failure(monkeypatch):
    """A persistently failing/hanging news feed degrades to [] (callers treat it as
    no-news / HOLD) instead of crashing the scan — and never raises."""
    monkeypatch.setattr(alpaca_client, "NEWS_FETCH_BACKOFF_S", 0.0)
    calls = {"n": 0}

    class DeadClient:
        def __init__(self, **_):
            pass

        def get_news(self, _req):
            calls["n"] += 1
            raise RuntimeError("read timeout=None")

    monkeypatch.setattr(alpaca_client, "_client", lambda: DeadClient())

    articles = await alpaca_client.get_recent_news()
    assert articles == []  # fail closed, no exception propagated
    assert calls["n"] == alpaca_client.NEWS_FETCH_RETRIES + 1  # all attempts used


async def test_get_recent_news_tolerates_missing_fields(monkeypatch):
    raw_items = [
        SimpleNamespace(headline="No symbols article"),  # no summary/url/symbols
    ]

    class FakeClient:
        def __init__(self, **_):
            pass

        def get_news(self, _req):
            return SimpleNamespace(news=raw_items)

    monkeypatch.setattr(alpaca_client, "_client", lambda: FakeClient())

    articles = await alpaca_client.get_recent_news()
    assert len(articles) == 1
    assert articles[0].headline == "No symbols article"
    assert articles[0].summary == ""
    assert articles[0].symbols == ()


async def test_get_recent_news_parses_real_newsset_shape(monkeypatch):
    """Regression: alpaca-py returns NewsSet with .data == {"news": [...]} (NO
    .news attr). The old code did `items = raw.data` and iterated the dict's
    KEYS → one empty article every fetch → the bot ran with zero news. This is
    the shape production actually returns; it must parse to real articles."""
    raw_items = [
        SimpleNamespace(
            headline="Michigan Consumer Sentiment beats",
            summary="June 48.9 vs 46.1 est.", url="https://example.com/1",
            created_at=datetime(2026, 6, 12, 14, 0, tzinfo=UTC),
            symbols=["SPY"], source="alpaca",
        ),
    ]

    class FakeClient:
        def __init__(self, **_):
            pass

        def get_news(self, _req):
            return SimpleNamespace(data={"news": raw_items})  # the real shape

    monkeypatch.setattr(alpaca_client, "_client", lambda: FakeClient())
    articles = await alpaca_client.get_recent_news(("SPY",))
    assert len(articles) == 1
    assert articles[0].headline == "Michigan Consumer Sentiment beats"


def test_unwrap_news_shapes():
    # NewsSet.data dict (production), bare list, .news attr, and junk → [].
    assert alpaca_client._unwrap_news(SimpleNamespace(data={"news": [1, 2, 3]})) == [1, 2, 3]
    assert alpaca_client._unwrap_news(SimpleNamespace(data=[4, 5])) == [4, 5]
    assert alpaca_client._unwrap_news(SimpleNamespace(news=[6])) == [6]
    assert alpaca_client._unwrap_news(SimpleNamespace(data={"foo": "bar"})) == []
    assert alpaca_client._unwrap_news(object()) == []


# ----------------- trading client -----------------


async def test_get_account_parses_snapshot(monkeypatch):
    raw_account = SimpleNamespace(
        account_number="A123",
        status="ACTIVE",
        multiplier="1",
        cash="12345.67",
        buying_power="12345.67",
        equity="20000.00",
        portfolio_value="20000.00",
        pattern_day_trader=False,
        trading_blocked=False,
        account_blocked=False,
    )

    class FakeTrading:
        def __init__(self, **_):
            pass

        def get_account(self):
            return raw_account

    monkeypatch.setattr(alpaca_client, "_trading_client", lambda: FakeTrading())

    acc = await alpaca_client.get_account()
    assert acc.multiplier == "1"
    assert acc.cash == Decimal("12345.67")
    assert acc.status == "ACTIVE"
    assert acc.account_blocked is False


async def test_get_positions_parses_list(monkeypatch):
    raw = [
        SimpleNamespace(
            symbol="SPY", qty="10", avg_entry_price="450",
            market_value="4600", unrealized_pl="100",
            current_price="460", side="long", asset_class="us_equity",
        ),
        SimpleNamespace(
            symbol="QQQ", qty="-5", avg_entry_price="400",
            market_value="-2050", unrealized_pl="-50",
            current_price="410", side="short", asset_class="us_equity",
        ),
    ]

    class FakeTrading:
        def __init__(self, **_):
            pass

        def get_all_positions(self):
            return raw

    monkeypatch.setattr(alpaca_client, "_trading_client", lambda: FakeTrading())

    positions = await alpaca_client.get_positions()
    assert len(positions) == 2
    assert positions[0].symbol == "SPY"
    assert positions[0].qty == Decimal("10")
    assert positions[1].qty == Decimal("-5")


async def test_cancel_all_orders_returns_count(monkeypatch):
    class FakeTrading:
        def __init__(self, **_):
            pass

        def cancel_orders(self):
            return ["resp1", "resp2", "resp3"]

    monkeypatch.setattr(alpaca_client, "_trading_client", lambda: FakeTrading())
    assert await alpaca_client.cancel_all_orders() == 3


async def test_close_all_positions_returns_count(monkeypatch):
    received_kwargs: dict = {}

    class FakeTrading:
        def __init__(self, **_):
            pass

        def close_all_positions(self, cancel_orders=None):
            received_kwargs["cancel_orders"] = cancel_orders
            return ["closed1", "closed2"]

    monkeypatch.setattr(alpaca_client, "_trading_client", lambda: FakeTrading())
    assert await alpaca_client.close_all_positions(True) == 2
    assert received_kwargs["cancel_orders"] is True


# ----------------- options data feed (OPRA cutover) -----------------


def test_options_feed_resolves_indicative_and_opra(monkeypatch):
    from alpaca.data.enums import OptionsFeed
    s = alpaca_client.get_settings()  # the reference alpaca_client actually reads
    monkeypatch.setattr(s, "alpaca_options_feed", "indicative")
    assert alpaca_client._options_feed() == OptionsFeed.INDICATIVE
    monkeypatch.setattr(s, "alpaca_options_feed", "opra")
    assert alpaca_client._options_feed() == OptionsFeed.OPRA


async def test_get_options_chain_passes_configured_feed(monkeypatch):
    """get_options_chain must set the request feed from config (default indicative);
    without it alpaca-py silently uses indicative even when OPRA-subscribed."""
    from alpaca.data.enums import OptionsFeed

    captured: dict = {}

    class FakeOptClient:
        def get_option_chain(self, req):
            captured["feed"] = req.feed
            return {}  # empty chain is fine — we only assert the feed

    monkeypatch.setattr(alpaca_client, "_options_client", lambda: FakeOptClient())
    monkeypatch.setattr(alpaca_client.get_settings(), "alpaca_options_feed", "opra")

    await alpaca_client.get_options_chain("SPY")
    assert captured["feed"] == OptionsFeed.OPRA


def test_bounded_client_applies_default_timeout():
    # A hung Alpaca response once froze the condor spot poller for ~5 min
    # (`read timeout=None`). Every client must send a timeout to the socket.
    seen = []

    class _Session:
        def request(self, method, url, **kwargs):
            seen.append(kwargs.get("timeout"))
            return "ok"

    client = SimpleNamespace(_session=_Session())
    alpaca_client._bounded(client)

    assert client._session.request("GET", "https://x") == "ok"
    client._session.request("GET", "https://x", timeout=3)
    assert seen == [alpaca_client.HTTP_TIMEOUT_S, 3]


def test_all_factories_are_bounded(monkeypatch):
    def bounded(c):
        c.bounded = True
        return c

    monkeypatch.setattr(alpaca_client, "_bounded", bounded)
    for cls in ("NewsClient", "TradingClient", "OptionHistoricalDataClient",
                "StockHistoricalDataClient"):
        monkeypatch.setattr(alpaca_client, cls,
                            lambda **kw: SimpleNamespace(_session=SimpleNamespace(headers={})))
    for factory in (alpaca_client._client, alpaca_client._trading_client,
                    alpaca_client._options_client, alpaca_client._stock_client):
        assert factory().bounded


def test_clients_are_reused_per_thread(monkeypatch):
    """One client (one requests.Session / socket pool) per thread, not per call —
    per-call clients leaked a socket each until GC (EMFILE on 2026-10-30)."""
    import threading

    monkeypatch.setattr(alpaca_client, "_bounded", lambda c: c)
    monkeypatch.setattr(alpaca_client, "StockHistoricalDataClient",
                        lambda **kw: SimpleNamespace(_session=SimpleNamespace(headers={})))
    a, b = alpaca_client._stock_client(), alpaca_client._stock_client()
    assert a is b
    # no keep-alive: a reused connection Alpaca had closed raised RemoteDisconnected
    assert a._session.headers["Connection"] == "close"
    other = []
    t = threading.Thread(target=lambda: other.append(alpaca_client._stock_client()))
    t.start(); t.join()
    assert other[0] is not a
