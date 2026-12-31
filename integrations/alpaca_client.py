"""Async wrapper around `alpaca-py` for market data, news, and trading.

`alpaca-py` is synchronous; we wrap calls in `asyncio.to_thread()` to avoid
blocking the event loop that Discord + the scheduler share.

Read paths (account, positions, orders, news) are cheap. Write paths
(cancel, close) are exercised by the risk manager's kill switch and by
Phase 2 trade execution. Every write call logs structured event lines.
"""

from __future__ import annotations

import asyncio
import functools
import re
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum

from alpaca.data.historical.news import NewsClient
from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.enums import DataFeed, OptionsFeed
from alpaca.data.requests import (
    NewsRequest,
    OptionChainRequest,
    StockBarsRequest,
    StockLatestQuoteRequest,
)
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import (
    OrderClass,
    OrderSide,
    PositionIntent,
    TimeInForce,
)
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, OptionLegRequest

from trademaster.config import get_settings
from trademaster.logging import get_logger
from trademaster.timeutils import to_et

log = get_logger(__name__)

DEFAULT_WATCHLIST = ("SPY", "QQQ", "IWM", "DIA")


@dataclass(frozen=True)
class NewsArticle:
    headline: str
    summary: str
    url: str
    created_at: datetime
    symbols: tuple[str, ...]
    source: str


# alpaca-py sends every request through a requests.Session with NO timeout, so a
# stalled Alpaca response blocks the calling job forever (`read timeout=None`). On
# 2026-10-27 a hung get_clock froze the 15s condor spot poller for ~5 min while a
# stop was arming. Bound every request at the socket so callers get an exception
# (which they already handle) instead of a hang.
HTTP_TIMEOUT_S = (5.0, 20.0)  # (connect, read)


def _bounded(client):
    """Give `client`'s HTTP session a default timeout; an explicit one still wins."""
    session = client._session
    unbounded = session.request

    @functools.wraps(unbounded)
    def request(method, url, **kwargs):
        kwargs.setdefault("timeout", HTTP_TIMEOUT_S)
        return unbounded(method, url, **kwargs)

    session.request = request
    return client


_thread_clients = threading.local()


def _cached(cls, **kwargs):
    """One bounded client per (class, credentials) per thread.

    Each alpaca-py client owns a requests.Session with its own connection pool, and
    building a fresh one per call left a socket open per call until Python's cyclic
    GC got round to it. On 2026-10-30 the 15s tier-1 poll escalated a full exit sweep
    every 15s for 3h and the daemon hit EMFILE (1024 fds) — clock, quote and sweep
    calls all failed. Per-thread because a requests.Session is not thread-safe and
    the sync SDK runs on the (bounded) asyncio.to_thread pool."""
    cache = getattr(_thread_clients, "clients", None)
    if cache is None:
        cache = _thread_clients.clients = {}
    key = (cls, tuple(sorted(kwargs.items())))
    client = cache.get(key)
    if client is None:
        client = cache[key] = _bounded(cls(**kwargs))
        # No keep-alive. A reused pooled connection that Alpaca has already closed
        # fails the next request with RemoteDisconnected (17 on 2026-11-02, the first
        # day on cached clients; 0 before). requests won't retry it, and retrying is
        # unsafe for order POSTs anyway. A fresh connection per request avoids it and
        # still closes the socket at once, so no fd builds up.
        client._session.headers["Connection"] = "close"
    return client


def _client() -> NewsClient:
    settings = get_settings()
    return _cached(
        NewsClient,
        api_key=settings.alpaca_api_key.get_secret_value(),
        secret_key=settings.alpaca_api_secret.get_secret_value(),
    )


def _trading_client() -> TradingClient:
    """Trading client. Uses `paper=True` when TRADING_MODE=paper."""
    settings = get_settings()
    return _cached(
        TradingClient,
        api_key=settings.alpaca_api_key.get_secret_value(),
        secret_key=settings.alpaca_api_secret.get_secret_value(),
        paper=settings.trading_mode == "paper",
    )


@dataclass(frozen=True)
class AccountSnapshot:
    """Normalized account fields the risk manager needs."""

    account_number: str
    status: str
    multiplier: str  # "1" for cash account; "2"/"4" for margin (D-001)
    cash: Decimal
    buying_power: Decimal
    equity: Decimal
    portfolio_value: Decimal
    pattern_day_trader: bool
    trading_blocked: bool
    account_blocked: bool


@dataclass(frozen=True)
class PositionSnapshot:
    symbol: str
    qty: Decimal  # signed: positive long, negative short
    avg_entry_price: Decimal
    market_value: Decimal
    unrealized_pl: Decimal
    current_price: Decimal
    side: str  # "long" or "short"
    asset_class: str


def _enum_str(v) -> str:
    """alpaca-py returns some fields as enums; we want the underlying string value."""
    if isinstance(v, Enum):
        return str(v.value)
    return str(v)


def _to_account(raw) -> AccountSnapshot:
    return AccountSnapshot(
        account_number=_enum_str(getattr(raw, "account_number", "")),
        status=_enum_str(getattr(raw, "status", "")),
        multiplier=_enum_str(getattr(raw, "multiplier", "")),
        cash=Decimal(str(getattr(raw, "cash", "0") or "0")),
        buying_power=Decimal(str(getattr(raw, "buying_power", "0") or "0")),
        equity=Decimal(str(getattr(raw, "equity", "0") or "0")),
        portfolio_value=Decimal(str(getattr(raw, "portfolio_value", "0") or "0")),
        pattern_day_trader=bool(getattr(raw, "pattern_day_trader", False)),
        trading_blocked=bool(getattr(raw, "trading_blocked", False)),
        account_blocked=bool(getattr(raw, "account_blocked", False)),
    )


def _to_position(raw) -> PositionSnapshot:
    return PositionSnapshot(
        symbol=str(getattr(raw, "symbol", "")),
        qty=Decimal(str(getattr(raw, "qty", "0") or "0")),
        avg_entry_price=Decimal(str(getattr(raw, "avg_entry_price", "0") or "0")),
        market_value=Decimal(str(getattr(raw, "market_value", "0") or "0")),
        unrealized_pl=Decimal(str(getattr(raw, "unrealized_pl", "0") or "0")),
        current_price=Decimal(str(getattr(raw, "current_price", "0") or "0")),
        side=str(getattr(raw, "side", "")),
        asset_class=str(getattr(raw, "asset_class", "")),
    )


async def get_account() -> AccountSnapshot:
    """Fetch the current Alpaca account snapshot."""

    def _fetch() -> AccountSnapshot:
        return _to_account(_trading_client().get_account())

    return await asyncio.to_thread(_fetch)


@dataclass(frozen=True)
class MarketClock:
    timestamp: datetime
    is_open: bool
    next_open: datetime
    next_close: datetime


async def get_market_clock() -> MarketClock:
    """Authoritative market-open check (handles holidays)."""

    def _fetch() -> MarketClock:
        c = _trading_client().get_clock()
        return MarketClock(
            timestamp=getattr(c, "timestamp", datetime.now(UTC)),
            is_open=bool(getattr(c, "is_open", False)),
            next_open=getattr(c, "next_open", datetime.now(UTC)),
            next_close=getattr(c, "next_close", datetime.now(UTC)),
        )

    return await asyncio.to_thread(_fetch)


async def get_positions() -> list[PositionSnapshot]:
    """List all open positions."""

    def _fetch() -> list[PositionSnapshot]:
        return [_to_position(p) for p in _trading_client().get_all_positions()]

    return await asyncio.to_thread(_fetch)


async def get_unrealized_pnl() -> Decimal:
    """Sum of unrealized_pl across all open positions.

    Returns Decimal("0") on any error so a connectivity blip never halts trading.
    """
    try:
        positions = await get_positions()
        return sum(
            Decimal(str(getattr(p, "unrealized_pl", 0) or 0)) for p in positions
        )
    except Exception:  # noqa: BLE001
        return Decimal("0")


async def cancel_all_orders() -> int:
    """Cancel every open order. Returns count cancelled."""

    def _do() -> int:
        results = _trading_client().cancel_orders()
        n = len(results) if hasattr(results, "__len__") else 0
        log.warning("alpaca_cancel_all_orders", count=n)
        return n

    return await asyncio.to_thread(_do)


async def close_all_positions(cancel_orders: bool = True) -> int:
    """Close every position at market. Returns count closed.

    `cancel_orders=True` also cancels any open orders first.
    """

    def _do() -> int:
        results = _trading_client().close_all_positions(cancel_orders=cancel_orders)
        n = len(results) if hasattr(results, "__len__") else 0
        log.warning("alpaca_close_all_positions", count=n, cancelled_orders=cancel_orders)
        return n

    return await asyncio.to_thread(_do)


async def close_position(symbol: str) -> str:
    """Liquidate a single position (whole quantity) at market. Returns the order id.

    Used to flatten equity shares left behind by an option assignment — the account
    is never meant to hold stock, so a residual underlying position ties up buying
    power until it's sold.
    """

    def _do() -> str:
        order = _trading_client().close_position(symbol)
        oid = str(getattr(order, "id", ""))
        log.warning("alpaca_close_position", symbol=symbol, order_id=oid)
        return oid

    return await asyncio.to_thread(_do)


def _to_article(raw) -> NewsArticle:
    """Normalize an alpaca-py news object to our dataclass."""
    return NewsArticle(
        headline=getattr(raw, "headline", "") or "",
        summary=getattr(raw, "summary", "") or "",
        url=getattr(raw, "url", "") or "",
        created_at=getattr(raw, "created_at", datetime.now(UTC)),
        symbols=tuple(getattr(raw, "symbols", []) or []),
        source=getattr(raw, "source", "alpaca") or "alpaca",
    )


# The alpaca-py NewsClient issues its request with NO read timeout, so a stalled
# data.alpaca.markets response hangs indefinitely (`read timeout=None`) and takes the
# whole scan down. Enforce a fast timeout at the async layer + a few retries.
NEWS_FETCH_TIMEOUT_S = 10.0
NEWS_FETCH_RETRIES = 2
NEWS_FETCH_BACKOFF_S = 1.0


async def get_recent_news(
    symbols: tuple[str, ...] = DEFAULT_WATCHLIST,
    *,
    hours_back: int = 18,
    limit: int = 50,
) -> list[NewsArticle]:
    """Fetch news articles for the given symbols in the last `hours_back` hours.

    Sorted newest-first. Returns at most `limit` articles. Each attempt is bounded
    by NEWS_FETCH_TIMEOUT_S and retried up to NEWS_FETCH_RETRIES times; on persistent
    failure it degrades to [] (callers treat no-news as HOLD/skip) rather than
    crashing the caller — a stalled/ flaky news feed must not take down the scan.
    """

    def _fetch() -> list[NewsArticle]:
        req = NewsRequest(
            symbols=",".join(symbols),
            start=datetime.now(UTC) - timedelta(hours=hours_back),
            end=datetime.now(UTC),
            limit=limit,
            sort="desc",
        )
        raw = _client().get_news(req)
        items = _unwrap_news(raw)
        # Guard on `headline` so a shape we don't recognize yields 0 articles,
        # not a list of empty ones (the bug that silently starved the bot of news).
        return [_to_article(a) for a in items if hasattr(a, "headline")]

    last_err: Exception | None = None
    for attempt in range(NEWS_FETCH_RETRIES + 1):
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_fetch), timeout=NEWS_FETCH_TIMEOUT_S
            )
        except Exception as e:  # noqa: BLE001 — timeout/connection/API blip → retry, then fail closed
            last_err = e
            log.warning(
                "get_recent_news_attempt_failed",
                attempt=attempt + 1,
                retries=NEWS_FETCH_RETRIES,
                error=str(e),
                error_type=type(e).__name__,
            )
            if attempt < NEWS_FETCH_RETRIES:
                await asyncio.sleep(NEWS_FETCH_BACKOFF_S * (attempt + 1))
    log.warning(
        "get_recent_news_failed_empty",
        error=str(last_err),
        error_type=type(last_err).__name__ if last_err else None,
    )
    return []


def _unwrap_news(raw) -> list:
    """Extract the list of news objects from alpaca-py's get_news() response.

    alpaca-py returns a NewsSet whose `.data` is a dict {"news": [News, ...]}.
    The old code did `items = raw.data` and then iterated it — iterating a dict
    yields its KEYS ("news"), so every fetch produced exactly one empty article
    and the bot ran with no news. Unwrap to the actual list; tolerate the bare-
    list and `.news` shapes too. Anything unrecognized → [] (fail closed)."""
    data = getattr(raw, "data", None)
    if isinstance(data, dict):
        return list(data.get("news", []))
    if isinstance(data, list):
        return data
    news = getattr(raw, "news", None)
    if isinstance(news, list):
        return news
    return raw if isinstance(raw, list) else []


# ====================================================================
# Options
# ====================================================================


_OCC_RE = re.compile(
    r"^(?P<root>[A-Z]+)(?P<yy>\d{2})(?P<mm>\d{2})(?P<dd>\d{2})"
    r"(?P<kind>[CP])(?P<strike>\d{8})$"
)


def build_occ_symbol(
    ticker: str,
    expiry: date,
    option_type: str,
    strike: float,
) -> str:
    """Build an OCC option symbol, e.g. 'SPY260512C00500000'.

    `option_type` is "call", "put", "BUY_CALL", or "BUY_PUT".
    """
    kind = "C" if "call" in option_type.lower() else "P"
    strike_int = round(strike * 1000)
    return f"{ticker}{expiry.strftime('%y%m%d')}{kind}{strike_int:08d}"


def parse_occ_symbol(occ: str) -> tuple[str, date, str, Decimal]:
    """Parse an OCC option symbol like 'SPY240315P00495000'.

    Returns (underlying, expiry, option_type, strike). Raises ValueError if
    the symbol does not match the OCC 21-char format.
    """
    m = _OCC_RE.match(occ.strip())
    if not m:
        raise ValueError(f"not a valid OCC symbol: {occ!r}")
    yy, mm, dd = int(m["yy"]), int(m["mm"]), int(m["dd"])
    year = 2000 + yy
    expiry = date(year, mm, dd)
    option_type = "call" if m["kind"] == "C" else "put"
    strike = Decimal(m["strike"]) / Decimal("1000")
    return m["root"], expiry, option_type, strike


def _options_client() -> OptionHistoricalDataClient:
    settings = get_settings()
    return _cached(
        OptionHistoricalDataClient,
        api_key=settings.alpaca_api_key.get_secret_value(),
        secret_key=settings.alpaca_api_secret.get_secret_value(),
    )


def _options_feed() -> OptionsFeed:
    """Resolve the configured options feed. 'opra' (real-time, needs the Algo
    Trader Plus subscription) for live; 'indicative' (free, delayed) otherwise.
    Unknown values fall back to indicative so a typo can't silently request a
    feed we can't serve."""
    return (
        OptionsFeed.OPRA
        if get_settings().alpaca_options_feed == "opra"
        else OptionsFeed.INDICATIVE
    )


@dataclass(frozen=True)
class OptionQuote:
    """Normalized snapshot for one option contract."""

    occ_symbol: str
    underlying: str
    strike: Decimal
    expiry: date
    option_type: str  # "call" or "put"
    bid: Decimal
    ask: Decimal
    mid: Decimal
    delta: Decimal | None
    gamma: Decimal | None
    theta: Decimal | None
    vega: Decimal | None
    implied_volatility: Decimal | None

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid


def _to_decimal(v) -> Decimal | None:
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except (ValueError, ArithmeticError):
        return None


def _snapshot_to_quote(occ_symbol: str, snap) -> OptionQuote | None:
    """Convert an alpaca-py OptionsSnapshot to OptionQuote. Skips malformed entries."""
    try:
        underlying, expiry, option_type, strike = parse_occ_symbol(occ_symbol)
    except ValueError:
        return None

    quote = getattr(snap, "latest_quote", None)
    bid = _to_decimal(getattr(quote, "bid_price", None)) or Decimal("0")
    ask = _to_decimal(getattr(quote, "ask_price", None)) or Decimal("0")
    if bid <= 0 and ask <= 0:
        return None  # no live market

    greeks = getattr(snap, "greeks", None)
    return OptionQuote(
        occ_symbol=occ_symbol,
        underlying=underlying,
        strike=strike,
        expiry=expiry,
        option_type=option_type,
        bid=bid,
        ask=ask,
        mid=(bid + ask) / 2,
        delta=_to_decimal(getattr(greeks, "delta", None)) if greeks else None,
        gamma=_to_decimal(getattr(greeks, "gamma", None)) if greeks else None,
        theta=_to_decimal(getattr(greeks, "theta", None)) if greeks else None,
        vega=_to_decimal(getattr(greeks, "vega", None)) if greeks else None,
        implied_volatility=_to_decimal(getattr(snap, "implied_volatility", None)),
    )


async def get_options_chain(
    underlying: str,
    *,
    expiry: date | None = None,
    strike_lo: Decimal | None = None,
    strike_hi: Decimal | None = None,
    expiry_gte: date | None = None,
    expiry_lte: date | None = None,
) -> list[OptionQuote]:
    """Fetch the option chain for `underlying`, optionally filtered.

    `expiry` filters to a single expiration date (used for 0DTE: today).
    `strike_lo`/`strike_hi` clamp the strike range to keep the response small.
    Returns options with at least one quoted side. Sorted by (option_type, strike).
    """

    def _fetch() -> list[OptionQuote]:
        # feed: real-time OPRA in live (needs the subscription) vs free indicative
        # in paper. Without this explicit feed, alpaca-py defaults to indicative
        # even when subscribed — so it must be set for a live 0DTE cutover.
        kwargs: dict = {"underlying_symbol": underlying, "feed": _options_feed()}
        if expiry is not None:
            kwargs["expiration_date"] = expiry
        if strike_lo is not None:
            kwargs["strike_price_gte"] = float(strike_lo)
        if strike_hi is not None:
            kwargs["strike_price_lte"] = float(strike_hi)
        if expiry_gte is not None:
            kwargs["expiration_date_gte"] = expiry_gte
        if expiry_lte is not None:
            kwargs["expiration_date_lte"] = expiry_lte
        req = OptionChainRequest(**kwargs)
        snapshots = _options_client().get_option_chain(req)
        # snapshots is dict[occ_symbol -> OptionsSnapshot]
        quotes: list[OptionQuote] = []
        for occ, snap in (snapshots or {}).items():
            q = _snapshot_to_quote(occ, snap)
            if q is not None:
                quotes.append(q)
        quotes.sort(key=lambda q: (q.option_type, q.strike))
        return quotes

    return await asyncio.to_thread(_fetch)


# ====================================================================
# Stock quotes
# ====================================================================


@dataclass(frozen=True)
class StockQuote:
    symbol: str
    bid: Decimal
    ask: Decimal
    mid: Decimal
    timestamp: datetime


def _stock_client() -> StockHistoricalDataClient:
    settings = get_settings()
    return _cached(
        StockHistoricalDataClient,
        api_key=settings.alpaca_api_key.get_secret_value(),
        secret_key=settings.alpaca_api_secret.get_secret_value(),
    )


async def get_latest_stock_quote(symbol: str) -> StockQuote:
    """Return the latest top-of-book quote for `symbol`."""

    def _fetch() -> StockQuote:
        req = StockLatestQuoteRequest(symbol_or_symbols=symbol)
        resp = _stock_client().get_stock_latest_quote(req)
        # alpaca-py returns dict[symbol -> Quote]
        q = resp.get(symbol) if isinstance(resp, dict) else None
        if q is None:
            raise RuntimeError(f"no quote returned for {symbol}")
        bid = _to_decimal(getattr(q, "bid_price", None)) or Decimal("0")
        ask = _to_decimal(getattr(q, "ask_price", None)) or Decimal("0")
        return StockQuote(
            symbol=symbol,
            bid=bid,
            ask=ask,
            mid=(bid + ask) / 2 if (bid > 0 and ask > 0) else (bid or ask),
            timestamp=getattr(q, "timestamp", datetime.now(UTC)),
        )

    return await asyncio.to_thread(_fetch)


# ====================================================================
# Multi-leg option orders (iron condor entries + exits)
# ====================================================================


# Statuses that mean the order is settled — no need to keep polling.
_TERMINAL_ORDER_STATUSES = {
    "filled",
    "canceled",
    "cancelled",
    "expired",
    "rejected",
    "done_for_day",
    "replaced",
    "suspended",
}


@dataclass(frozen=True)
class OrderResult:
    order_id: str
    status: str
    filled_avg_price: Decimal | None
    filled_qty: Decimal
    submitted_at: datetime
    raw_status: str  # exact string Alpaca returned


def _to_order_result(raw) -> OrderResult:
    raw_status_field = getattr(raw, "status", "")
    return OrderResult(
        order_id=str(getattr(raw, "id", "")),
        status=_enum_str(raw_status_field).lower(),
        filled_avg_price=_to_decimal(getattr(raw, "filled_avg_price", None)),
        filled_qty=_to_decimal(getattr(raw, "filled_qty", 0)) or Decimal("0"),
        submitted_at=getattr(raw, "submitted_at", datetime.now(UTC)),
        raw_status=_enum_str(raw_status_field),
    )


@dataclass(frozen=True)
class IronCondorLegSpec:
    """One leg in a multi-leg order request."""

    occ_symbol: str
    side: str  # "buy" or "sell"
    position_intent: str  # "sell_to_open", "buy_to_open", "sell_to_close", "buy_to_close"
    ratio_qty: int = 1


def _build_limit_order(
    *,
    qty: int,
    limit_price: Decimal,
    side: str,  # net posture: "sell" for credit, "buy" for debit
    legs: list[IronCondorLegSpec],
) -> LimitOrderRequest:
    side_enum = OrderSide.SELL if side == "sell" else OrderSide.BUY
    return LimitOrderRequest(
        symbol="",  # ignored for MLEG
        qty=qty,
        side=side_enum,
        time_in_force=TimeInForce.DAY,
        order_class=OrderClass.MLEG,
        limit_price=float(limit_price),
        legs=[
            OptionLegRequest(
                symbol=leg.occ_symbol,
                ratio_qty=leg.ratio_qty,
                side=OrderSide.SELL if leg.side == "sell" else OrderSide.BUY,
                position_intent=PositionIntent(leg.position_intent),
            )
            for leg in legs
        ],
    )


async def submit_iron_condor_entry(
    *,
    qty: int,
    limit_credit_per_contract: Decimal,
    short_put: str,
    long_put: str,
    short_call: str,
    long_call: str,
) -> OrderResult:
    """Submit a 4-leg iron-condor open order (net credit, day TIF).

    `limit_credit_per_contract` is in dollars (e.g., 0.80 means $0.80 credit).
    Alpaca expects the per-share net price, not the per-contract dollars.
    Iron condor: short put + long put + short call + long call, all opening.
    """
    # Net price for the spread, in per-share dollars
    limit_price = (limit_credit_per_contract / Decimal("100")).quantize(Decimal("0.01"))

    legs = [
        IronCondorLegSpec(short_put, "sell", "sell_to_open"),
        IronCondorLegSpec(long_put, "buy", "buy_to_open"),
        IronCondorLegSpec(short_call, "sell", "sell_to_open"),
        IronCondorLegSpec(long_call, "buy", "buy_to_open"),
    ]
    order_req = _build_limit_order(
        qty=qty, limit_price=limit_price, side="sell", legs=legs
    )

    def _do() -> OrderResult:
        resp = _trading_client().submit_order(order_req)
        result = _to_order_result(resp)
        log.info(
            "alpaca_iron_condor_submitted",
            order_id=result.order_id,
            status=result.status,
            qty=qty,
            limit_price=str(limit_price),
        )
        return result

    return await asyncio.to_thread(_do)


async def submit_iron_condor_close(
    *,
    qty: int,
    limit_debit_per_contract: Decimal,
    short_put: str,
    long_put: str,
    short_call: str,
    long_call: str,
) -> OrderResult:
    """Close a 4-leg iron condor at a target net debit. Reverses each leg."""
    limit_price = (limit_debit_per_contract / Decimal("100")).quantize(Decimal("0.01"))
    legs = [
        IronCondorLegSpec(short_put, "buy", "buy_to_close"),
        IronCondorLegSpec(long_put, "sell", "sell_to_close"),
        IronCondorLegSpec(short_call, "buy", "buy_to_close"),
        IronCondorLegSpec(long_call, "sell", "sell_to_close"),
    ]
    order_req = _build_limit_order(
        qty=qty, limit_price=limit_price, side="buy", legs=legs
    )

    def _do() -> OrderResult:
        resp = _trading_client().submit_order(order_req)
        result = _to_order_result(resp)
        log.info(
            "alpaca_iron_condor_close_submitted",
            order_id=result.order_id,
            status=result.status,
            qty=qty,
            limit_price=str(limit_price),
        )
        return result

    return await asyncio.to_thread(_do)


async def get_single_option_quote(occ_symbol: str) -> "OptionQuote | None":
    """Fetch current bid/ask for one option contract by its OCC symbol.

    Returns None when the symbol is not listed or has no live market.
    """
    try:
        underlying, expiry, _opt_type, strike = parse_occ_symbol(occ_symbol)
    except ValueError:
        return None
    chain = await get_options_chain(
        underlying,
        expiry=expiry,
        strike_lo=strike - Decimal("0.5"),
        strike_hi=strike + Decimal("0.5"),
    )
    for q in chain:
        if q.occ_symbol == occ_symbol:
            return q
    return None


async def submit_single_option_buy(
    *,
    qty: int,
    occ_symbol: str,
    limit_price: Decimal,
) -> OrderResult:
    """Market buy-to-open with DAY — fills at best ask immediately; cancels at 4 PM if not.

    IOC is not supported for option orders on Alpaca (paper or live) — same
    restriction as sells. DAY achieves the same intent for liquid ATM options
    during RTH. `limit_price` is kept for logging reference only.
    """
    order_req = MarketOrderRequest(
        symbol=occ_symbol,
        qty=qty,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.DAY,
        position_intent=PositionIntent.BUY_TO_OPEN,
    )

    def _do() -> OrderResult:
        resp = _trading_client().submit_order(order_req)
        result = _to_order_result(resp)
        log.info(
            "alpaca_single_option_buy_submitted",
            occ=occ_symbol,
            qty=qty,
            ref_ask=str(limit_price),
            order_id=result.order_id,
            status=result.status,
        )
        return result

    return await asyncio.to_thread(_do)


async def submit_single_option_buy_to_close(
    *,
    qty: int,
    occ_symbol: str,
    limit_price: Decimal,
) -> OrderResult:
    """Market BUY-to-CLOSE with DAY — buys back a SHORT option leg to flatten it.

    Used by the assignment config's late-day leg-out: buy back an ITM/near-strike
    SHORT before expiry so a physically-settled underlying (SPY) can't assign shares
    overnight. Market/DAY fills at the ask during RTH; `limit_price` is a logging
    reference only. Distinct from submit_single_option_buy (BUY_TO_OPEN).
    """
    order_req = MarketOrderRequest(
        symbol=occ_symbol,
        qty=qty,
        side=OrderSide.BUY,
        time_in_force=TimeInForce.DAY,
        position_intent=PositionIntent.BUY_TO_CLOSE,
    )

    def _do() -> OrderResult:
        resp = _trading_client().submit_order(order_req)
        result = _to_order_result(resp)
        log.info(
            "alpaca_single_option_buy_to_close_submitted",
            occ=occ_symbol,
            qty=qty,
            ref_ask=str(limit_price),
            order_id=result.order_id,
            status=result.status,
        )
        return result

    return await asyncio.to_thread(_do)


async def submit_single_option_sell(
    *,
    qty: int,
    occ_symbol: str,
    limit_price: Decimal,
) -> OrderResult:
    """Market sell-to-close with DAY — fills at best bid immediately; cancels at 4 PM if not.

    IOC is not supported for option orders on Alpaca (paper or live).
    DAY achieves the same intent — fills instantly when liquidity exists for
    ATM/near-ATM options during RTH, and auto-cancels at market close.
    `limit_price` is kept for logging reference only.
    """
    order_req = MarketOrderRequest(
        symbol=occ_symbol,
        qty=qty,
        side=OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        position_intent=PositionIntent.SELL_TO_CLOSE,
    )

    def _do() -> OrderResult:
        resp = _trading_client().submit_order(order_req)
        result = _to_order_result(resp)
        log.info(
            "alpaca_single_option_sell_submitted",
            occ=occ_symbol,
            qty=qty,
            ref_bid=str(limit_price),
            order_id=result.order_id,
            status=result.status,
        )
        return result

    return await asyncio.to_thread(_do)


async def submit_single_option_limit(
    *,
    qty: int,
    occ_symbol: str,
    side: str,  # "buy" | "sell"
    position_intent: str,  # "buy_to_open" | "sell_to_close"
    limit_price: Decimal,
) -> OrderResult:
    """LIMIT single-leg option order, DAY. Used by the stock-options engine, where
    single-stock spreads are wide enough that a market order gives away real money.
    Caller waits/cancels (and decides whether to fall back to market on exits)."""
    order_req = LimitOrderRequest(
        symbol=occ_symbol,
        qty=qty,
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        limit_price=float(round(limit_price, 2)),
        position_intent=PositionIntent(position_intent),
    )

    def _do() -> OrderResult:
        resp = _trading_client().submit_order(order_req)
        result = _to_order_result(resp)
        log.info(
            "alpaca_single_option_limit_submitted",
            occ=occ_symbol, qty=qty, side=side, intent=position_intent,
            limit=str(round(limit_price, 2)), order_id=result.order_id,
            status=result.status,
        )
        return result

    return await asyncio.to_thread(_do)


async def get_order(order_id: str) -> OrderResult:
    """Fetch a single order's current status."""

    def _do() -> OrderResult:
        return _to_order_result(_trading_client().get_order_by_id(order_id))

    return await asyncio.to_thread(_do)


async def cancel_order(order_id: str) -> None:
    """Cancel an open order. No-op if the order is already in a terminal state."""

    def _do() -> None:
        try:
            _trading_client().cancel_order_by_id(order_id)
        except Exception as e:  # noqa: BLE001
            # Already filled/cancelled — safe to ignore
            log.debug("alpaca_cancel_order_noop", order_id=order_id, reason=str(e))

    await asyncio.to_thread(_do)


async def wait_for_order(
    order_id: str,
    *,
    timeout_s: float = 120.0,
    poll_interval_s: float = 1.5,
) -> OrderResult:
    """Poll `get_order` until the status is terminal or `timeout_s` elapses.

    Returns the last seen OrderResult — caller inspects `.status` to decide
    next steps (filled vs cancelled vs rejected). On timeout, returns the
    last observed state without raising; caller can choose to cancel.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    last: OrderResult | None = None
    while True:
        result = await get_order(order_id)
        last = result
        if result.status in _TERMINAL_ORDER_STATUSES:
            return result
        if asyncio.get_event_loop().time() >= deadline:
            log.warning(
                "alpaca_wait_for_order_timeout",
                order_id=order_id,
                last_status=result.status,
            )
            return result
        await asyncio.sleep(poll_interval_s)
    # Unreachable; mypy appeasement.
    return last  # type: ignore[return-value]


# ====================================================================
# Stock bars (for technical indicators)
# ====================================================================


@dataclass(frozen=True)
class Bar:
    """One OHLCV bar."""

    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    vwap: Decimal | None


def _to_bar(raw) -> Bar:
    return Bar(
        timestamp=getattr(raw, "timestamp", datetime.now(UTC)),
        open=_to_decimal(getattr(raw, "open", 0)) or Decimal("0"),
        high=_to_decimal(getattr(raw, "high", 0)) or Decimal("0"),
        low=_to_decimal(getattr(raw, "low", 0)) or Decimal("0"),
        close=_to_decimal(getattr(raw, "close", 0)) or Decimal("0"),
        volume=int(getattr(raw, "volume", 0) or 0),
        vwap=_to_decimal(getattr(raw, "vwap", None)),
    )


def _stock_feed(feed: str) -> DataFeed:
    """"iex" (free, ~2% of volume — the condor's ADX is tuned on it) or "sip" (all
    exchanges; needs the paid data plan)."""
    return DataFeed.SIP if feed == "sip" else DataFeed.IEX


async def get_daily_bars(
    symbol: str,
    *,
    limit: int = 10,
    feed: str = "iex",
) -> list[Bar]:
    """Fetch the last `limit` daily bars (one bar per session).

    Unlike get_recent_bars, this does NOT anchor to today's open —
    it looks back across multiple calendar days to build multi-session context.
    Used for week-trend, previous close, MA5/MA10 calculations.
    """
    def _fetch() -> list[Bar]:
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        # IEX returns nothing for a bare `limit` request with no start date
        # (esp. outside market hours), which silently breaks ADX / prev-close /
        # MA features. Anchor an explicit lookback window: ~2× the requested
        # sessions in calendar days (+10 buffer for weekends/holidays).
        window_days = limit * 2 + 10
        start = datetime.now(UTC) - timedelta(days=window_days)
        # Alpaca returns bars OLDEST-first from `start` and truncates at the API
        # `limit`. Passing `limit` here would keep the OLDEST `limit` sessions of
        # the window, not the newest — observed live: limit=10 returned 3-week-
        # stale bars (newest 06-16), which silently broke the settlement
        # reconciler (`_underlying_close_on` never found the expiry date, so
        # expired 0DTE condors never settled). Over-fetch the whole window and
        # slice the tail instead. `window_days` >= sessions-in-window always.
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame(1, TimeFrameUnit.Day),
            start=start,
            limit=window_days + 5,
            feed=_stock_feed(feed),
        )
        resp = _stock_client().get_stock_bars(req)
        if isinstance(resp, dict):
            raw_bars = resp.get(symbol, [])
        elif hasattr(resp, "data"):
            raw_bars = resp.data.get(symbol, []) if isinstance(resp.data, dict) else resp.data
        else:
            raw_bars = []
        return [_to_bar(b) for b in raw_bars][-limit:]

    return await asyncio.to_thread(_fetch)


# Extended-hours span IEX returns on multi-day fetches before our RTH filter:
# ~04:00–20:00 ET = 16h. Used to size req_limit so the oldest-first response
# always spans start→now instead of exhausting on prior sessions.
_EXT_HOURS_MIN = 16 * 60
# Calendar-day cushion added on top of the session walk-back. The walk only
# accounts for weekends; it CANNOT see market holidays. A Monday whose computed
# "1 session back" lands on a holiday (e.g. Juneteenth 2026-06-19, Good Friday)
# would otherwise anchor `start` to a no-data day and fetch ZERO warmup bars,
# leaving EMA50/volume_ratio_20 None for the first ~4h of the session (observed
# live 2026-06-22). Five extra calendar days absorbs any single holiday plus a
# long weekend. Over-fetched older bars are harmlessly trimmed by bars[-limit:].
_HOLIDAY_PAD_DAYS = 5


def _warmup_window(
    now_et: datetime,
    *,
    warmup_days: int,
    limit: int,
    timeframe_minutes: int,
) -> tuple[datetime, int]:
    """Compute (start, req_limit) for a warmup bar fetch.

    Walks back `warmup_days` trading sessions (weekend-padded) plus a fixed
    holiday safety margin, then sizes req_limit to cover the whole start→now
    span INCLUDING extended-hours bars (filtered out later), so the oldest-first
    Alpaca response always reaches today's latest bar. Pure/synchronous so the
    calendar math is unit-testable without hitting the network.
    """
    weekday = now_et.weekday()  # 0=Mon ... 4=Fri
    days_back = warmup_days
    # Walking back across the weekend costs 2 extra calendar days per Monday.
    for _ in range(warmup_days):
        if weekday == 0:  # Monday → previous Friday
            days_back += 2
        weekday = (weekday - 1) % 7
    days_back += _HOLIDAY_PAD_DAYS
    start = (now_et - timedelta(days=days_back)).replace(
        hour=9, minute=30, second=0, microsecond=0
    )
    bars_per_day = max(1, _EXT_HOURS_MIN // timeframe_minutes)
    req_limit = days_back * bars_per_day + limit + 50
    return start, req_limit


async def get_recent_bars(
    symbol: str,
    *,
    timeframe_minutes: int = 5,
    limit: int = 30,
    warmup_days: int = 0,
    feed: str = "iex",
) -> list[Bar]:
    """Fetch the last `limit` bars at `timeframe_minutes` granularity.

    Returns oldest-first.

    By default (warmup_days=0), anchors to today's RTH open (9:30 AM ET) so
    the intraday agent sees real-time price action, not stale pre-market bars.
    Without an explicit start, Alpaca returns extended-hours bars from ~4 AM
    which causes the agent to miss the entire RTH session.

    With warmup_days>0, the fetch spans warmup_days+2 calendar days back so
    trend indicators that need long lookback (EMA50, volume_ratio_20) have
    valid values at today's market open instead of None for the first 1–4
    hours of the session. Extended-hours bars (pre-market 4-9:30 and
    post-market 16-20) ARE returned by IEX on multi-day spans and are
    filtered out in Python here so vol_ratio (current vs prior 20) compares
    today's RTH bar against prior RTH bars, not against a low-volume
    overnight tick. VWAP must still be session-anchored by the caller (see
    indicators.snapshot session_start_et parameter).
    """
    def _fetch() -> list[Bar]:
        tf = TimeFrame(timeframe_minutes, TimeFrameUnit.Minute)
        now_et = to_et(datetime.now(UTC))
        rth_open = now_et.replace(hour=9, minute=30, second=0, microsecond=0)

        if warmup_days > 0:
            start, req_limit = _warmup_window(
                now_et, warmup_days=warmup_days, limit=limit,
                timeframe_minutes=timeframe_minutes,
            )
        else:
            start = rth_open if now_et >= rth_open else now_et.replace(hour=4, minute=0, second=0, microsecond=0)
            req_limit = limit

        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=tf,
            limit=req_limit,
            start=start,
            feed=_stock_feed(feed),
        )
        resp = _stock_client().get_stock_bars(req)
        # BarSet is dict[symbol -> list[Bar]] or has a .data attribute
        if isinstance(resp, dict):
            raw_bars = resp.get(symbol, [])
        elif hasattr(resp, "data"):
            raw_bars = resp.data.get(symbol, []) if isinstance(resp.data, dict) else resp.data
        else:
            raw_bars = []
        bars = [_to_bar(b) for b in raw_bars]
        if warmup_days > 0:
            bars = [b for b in bars if _is_rth_et(b.timestamp)]
        return bars[-limit:]

    return await asyncio.to_thread(_fetch)


def _is_rth_et(ts: datetime) -> bool:
    """True if ts (any tz) falls inside US equity RTH: 9:30-16:00 ET, Mon-Fri."""
    et = to_et(ts)
    if et.weekday() >= 5:
        return False
    minutes = et.hour * 60 + et.minute
    return 9 * 60 + 30 <= minutes < 16 * 60
