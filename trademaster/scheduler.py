"""Schedules pre-market, intraday, and end-of-day events.

Equity events follow US market hours (RTH 9:30-16:00 ET).
Crypto events run 24/7 with their own cadence.

Channel routing (passed as named posters by the orchestrator):
- research_poster → #research (pre-market briefing + mid-day & closing analysis)
- signal_poster  → #signals  (broker-ready manual alerts: intraday scans,
                              iron-condor manual entry/exit signals)
- trade_poster   → #trades   (automated bot activity: order fills, exits,
                              P&L summaries)
- log_poster     → #logs     (scheduler errors, system diagnostics)
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, time as _time
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from agents.directional.executor import execute_directional_signal
from agents.directional.shadow import record_shadow_signal, score_shadow_signals, shadow_summary
from agents.directional.exit_monitor import (
    format_scale_out,
    run_directional_exit_monitor,
    run_trailing_stop_tick,
)
from agents.directional.intraday import (
    format_directional_signal,
    format_entry_combined,
    format_setup_forming,
    is_fresh_leg,
    run_directional_scan,
)
from agents.intraday.scan import run_intraday_scan
from agents.options.exit_monitor import (
    STRATEGY_NAME as STRATEGY_NAME_CONDOR,
    run_exit_monitor,
    spot_near_any_open_condor,
)
from agents.options.strategist import (
    run_deterministic_condor,
    run_iron_condor_strategist,
)
from agents.research.premarket import run_premarket_briefing
from decimal import Decimal

from integrations import alpaca_client
from trademaster.capital import (
    _DIRECTIONAL_STRATEGIES,
    directional_deployed_usd,
    directional_unrealized_pnl,
    get_effective_capital,
)
from trademaster.config import get_settings
from trademaster.db import get_today_realized_pnl, get_this_week_realized_pnl, get_today_trade_count, get_today_trade_count_by_conviction, get_today_directional_streak, get_today_failed_breakouts, make_session_factory
from trademaster.event_calendar import coverage_end, coverage_gaps, is_blackout_day
from trademaster.logging import get_logger
from trademaster import market_hours
from trademaster.state import get_state
from trademaster.timeutils import today_et, to_et
from trademaster.watchlist import load_tickers

# Prevents concurrent directional scans (stream + scheduler can both trigger).
_scan_in_progress: bool = False

# Per-ticker 15-min cooldown: short re-entry gap for SPY 0DTE where
# missing a 60-min window means missing the entire move.
_last_trade_open: dict[str, datetime] = {}
_TICKER_COOLDOWN_SECONDS = 900

# Per-(ticker, action) 30-min cooldown: blocks same-side re-entry (e.g.,
# BUY_CALL → BUY_CALL on SPY within 30 min). Allows the per-ticker cooldown
# to still permit a direction flip (BUY_CALL → BUY_PUT) if regime changes.
# Added after week 2026-W21 review surfaced trades #38/#39 — back-to-back
# BUY_CALLs on the same SPY 0DTE contract 16 min apart; #38 won +$232, #39
# lost −$1,215 doubling down on the same setup.
_last_trade_open_by_action: dict[tuple[str, str], datetime] = {}
_SAME_ACTION_COOLDOWN_SECONDS = 1800

# Per-(ticker, action) signal dedup: suppress Discord #signals spam when the
# same BUY_CALL/BUY_PUT fires repeatedly within 30 minutes.
_last_signal_posted: dict[tuple[str, str], datetime] = {}
_SIGNAL_DEDUP_SECONDS = 1800

# Throttle repeated iron-condor exit-error posts to #logs. A persistent broker
# condition (a stale resting order holding the legs, a 0DTE force-close intent
# mismatch) fails on every 5-min sweep; without this it posts an identical ⚠️
# each cycle. Every failure is still written to the journal — only the Discord
# post is deduped, keyed by a stable per-condition signature.
_last_ic_exit_error_post: dict[str, datetime] = {}
_IC_EXIT_ERROR_REPOST_SECONDS = 1800  # re-alert the same condition ≤ once / 30 min


def _should_post_ic_exit_error(sig: str, now: datetime) -> bool:
    """True if an iron-condor exit error with this signature hasn't been posted to
    #logs within the throttle window (records the post time as a side effect)."""
    last = _last_ic_exit_error_post.get(sig)
    if last is None or (now - last).total_seconds() >= _IC_EXIT_ERROR_REPOST_SECONDS:
        _last_ic_exit_error_post[sig] = now
        return True
    return False


log = get_logger(__name__)

PREMARKET_TZ = "America/New_York"

PROJECT_ROOT = Path(__file__).parent.parent
_HEALTH_CHECK_SCRIPT = PROJECT_ROOT / "scripts" / "trade_health_check.py"


Poster = Callable[[str], Awaitable[None]]
ClockFetcher = Callable[[], Awaitable[alpaca_client.MarketClock]]


async def _noop_poster(_text: str) -> None:
    return None


# ----------------- premarket -----------------


async def _premarket_job(
    *,
    research_poster: Poster,
    log_poster: Poster = _noop_poster,
) -> None:
    """Runs the briefing and forwards the text to #research."""
    try:
        text, _signal = await run_premarket_briefing()
    except Exception as e:  # noqa: BLE001
        log.error("premarket_job_failed", error=str(e), error_type=type(e).__name__)
        await log_poster(f"⚠️ Pre-market briefing failed: `{type(e).__name__}: {e}`")
        return
    await research_poster(text)


# ----------------- market analysis (#research) -----------------


async def _market_analysis_job(
    *,
    research_poster: Poster,
    log_poster: Poster = _noop_poster,
    mode: str = "intraday",
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Post a single market-analysis update to #research.

    `mode="intraday"` is the once-a-day mid-day update (skipped if the market
    is closed); `mode="close"` is the end-of-day wrap with tomorrow's outlook.
    """
    if get_state().is_paused():
        log.info("market_analysis_skipped_paused", mode=mode)
        return

    try:
        clock = await clock_fetcher()
    except Exception as e:  # noqa: BLE001
        log.warning("market_analysis_clock_failed", error=str(e), mode=mode)
        return

    # The mid-day update only makes sense while the market is open; the close
    # wrap runs after the bell (market closed) so it isn't gated on is_open.
    if mode == "intraday" and not clock.is_open:
        log.info("market_analysis_skipped_closed", mode=mode)
        return

    try:
        from agents.research.market_analysis import run_market_analysis
        report = await run_market_analysis(mode=mode)
    except Exception as e:  # noqa: BLE001
        log.error("market_analysis_job_failed", error=str(e),
                  error_type=type(e).__name__, mode=mode)
        await log_poster(f"⚠️ Market analysis ({mode}) failed: `{type(e).__name__}: {e}`")
        return

    await research_poster(report)


# ----------------- intraday scan -----------------


async def _intraday_scan_job(
    *,
    signal_poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Skip if paused or market closed; otherwise scan and post manual signal."""
    state = get_state()
    if state.is_paused():
        log.info("intraday_scan_skipped_paused", paused_until=str(state.paused_until))
        return

    try:
        clock = await clock_fetcher()
    except Exception as e:  # noqa: BLE001
        log.warning("intraday_scan_clock_failed", error=str(e))
        return

    if not clock.is_open:
        log.info("intraday_scan_skipped_closed", next_open=str(clock.next_open))
        return

    try:
        _signal, alert_text = await run_intraday_scan()
    except Exception as e:  # noqa: BLE001
        log.error("intraday_scan_failed", error=str(e), error_type=type(e).__name__)
        await log_poster(f"⚠️ Intraday scan failed: `{type(e).__name__}: {e}`")
        return

    if alert_text:
        await signal_poster(alert_text)


# ----------------- directional intraday signals + execution -----------------


async def _directional_scan_job(
    *,
    signal_poster: Poster,
    trade_poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Sweep watchlist for directional signals.

    Posts BUY signals to #signals and executes via Alpaca. Market-analysis
    narrative for #research is posted separately by `_market_analysis_job`
    (mid-day + close), not from this scan.
    """
    if get_state().is_directional_paused():
        log.info("directional_scan_skipped_paused")
        return

    # Daily loss limit: halt DIRECTIONAL if its realized + unrealized P&L exceeds
    # 15% of its OWN $10k pool (directional_capital_usd + directional-only
    # realized). Kept separate from the iron condor's $50k — a directional halt
    # pauses only directional (pause_directional), never the condor.
    settings = get_settings()
    capital = await get_effective_capital(
        make_session_factory(), strategy_group="directional"
    )

    # Capital floor: with 0 capital there's nothing to deploy and dividing
    # by it for the limit gives 0, which would tautologically trip "loss <= 0".
    # Halt directional outright instead of erroring.
    if capital <= Decimal("0"):
        get_state().pause_directional(hours=24)
        await log_poster(
            "🛑 Directional capital is $0 (cumulative losses exceed the $10k pool). "
            "Directional halted until tomorrow (condor unaffected)."
        )
        log.warning("scan_skipped_capital_zero")
        return

    # ---- Daily loss limit (directional pool only) ----
    limit_usd = capital * Decimal(str(settings.daily_loss_limit_pct))
    realized = get_today_realized_pnl(make_session_factory(), strategies=_DIRECTIONAL_STRATEGIES)
    unrealized = await directional_unrealized_pnl(make_session_factory())
    total_pnl = realized + unrealized
    if total_pnl <= -limit_usd:
        get_state().pause_directional(hours=24)
        pct = float(-total_pnl / capital * 100)
        await log_poster(
            f"🛑 Directional daily loss limit hit: **${float(total_pnl):.0f}** loss "
            f"({pct:.0f}% of ${float(capital):.0f} directional pool). "
            f"Directional halted until tomorrow (condor unaffected). "
            f"Realized: ${float(realized):.0f} | Unrealized: ${float(unrealized):.0f}"
        )
        log.warning(
            "daily_loss_limit_hit",
            total_pnl=float(total_pnl),
            limit_usd=float(limit_usd),
            capital=float(capital),
            realized=float(realized),
            unrealized=float(unrealized),
        )
        return

    # ---- Weekly loss limit (directional pool only) ----
    weekly_limit_usd = capital * Decimal(str(settings.weekly_loss_limit_pct))
    weekly_realized = get_this_week_realized_pnl(make_session_factory(), strategies=_DIRECTIONAL_STRATEGIES)
    weekly_total = weekly_realized + unrealized
    if weekly_total <= -weekly_limit_usd:
        days_until_monday = (7 - today_et().weekday()) % 7 or 7
        get_state().pause_directional(hours=days_until_monday * 24)
        pct = float(-weekly_total / capital * 100)
        await log_poster(
            f"🛑 Directional weekly loss limit hit: **${float(weekly_total):.0f}** loss "
            f"({pct:.0f}% of ${float(capital):.0f} directional pool). "
            f"Directional halted until Monday (condor unaffected)."
        )
        log.warning(
            "weekly_loss_limit_hit",
            weekly_total=float(weekly_total),
            weekly_limit_usd=float(weekly_limit_usd),
            capital=float(capital),
        )
        return

    # ---- Tiered max trades per day (0 = unlimited) ----
    if settings.max_trades_per_day > 0:
        conviction_counts = get_today_trade_count_by_conviction(make_session_factory())
        total_today = sum(conviction_counts.values())
        if total_today >= settings.max_trades_per_day:
            log.info("scan_skipped_max_trades_per_day", total=total_today,
                     limit=settings.max_trades_per_day)
            return

    # ---- Event blackout calendar (opt-in; disabled by default 2026-06-05) ----
    # We deliberately trade event days (NFP/CPI/FOMC) during paper validation to
    # test the LLM across every regime. Re-enable via settings.enable_event_blackout.
    if settings.enable_event_blackout:
        blackout_event = is_blackout_day(today_et())
        if blackout_event:
            log.info("scan_skipped_event_blackout", blackout=blackout_event)
            return

    # ---- Time of day filter ----
    et_now = to_et(datetime.now(UTC))
    h, m = settings.no_entry_before_et.split(":")
    no_entry_before = _time(int(h), int(m))
    h, m = settings.no_entry_after_et.split(":")
    no_entry_after = _time(int(h), int(m))
    if et_now.time() < no_entry_before or et_now.time() > no_entry_after:
        log.info("scan_skipped_time_filter", et_time=et_now.strftime("%H:%M"), window=f"{settings.no_entry_before_et}–{settings.no_entry_after_et}")
        return

    try:
        clock = await clock_fetcher()
    except Exception as e:  # noqa: BLE001
        log.warning("directional_scan_clock_failed", error=str(e))
        return

    if not clock.is_open:
        log.info("directional_scan_skipped_closed", next_open=str(clock.next_open))
        return

    global _scan_in_progress
    if _scan_in_progress:
        log.info("directional_scan_skipped_already_running")
        return
    _scan_in_progress = True
    try:
        decisions, _messages, _scan_report = await run_directional_scan()
    except Exception as e:  # noqa: BLE001
        log.error(
            "directional_scan_failed",
            error=str(e),
            error_type=type(e).__name__,
        )
        await log_poster(
            f"⚠️ Directional intraday scan failed: `{type(e).__name__}: {e}`"
        )
        return
    finally:
        _scan_in_progress = False

    # Pre-emptive "setup forming" alerts (Option A): for HOLD decisions that are
    # strong near-misses, post an anticipatory watch alert to #signals BEFORE any
    # entry. Deduped per (ticker, would-be direction) at 30 min so a setup that
    # keeps forming across scans doesn't spam the channel.
    forming_mode = get_settings().directional_mode
    for d in decisions:
        forming = (d.analysis or {}).get("forming") if d.analysis else None
        if not forming:
            continue
        fkey = ("forming", d.ticker, forming.get("would_be_action"))
        last = _last_signal_posted.get(fkey)
        if last and (datetime.now(UTC) - last).total_seconds() < _SIGNAL_DEDUP_SECONDS:
            continue
        await signal_poster(format_setup_forming(d, mode=forming_mode))
        _last_signal_posted[fkey] = datetime.now(UTC)

    # Auto-execute top 3 decisions by conviction. Built-in guards:
    # - 20% max total exposure cap (no new trades if too much deployed)
    # - 60-min per-ticker cooldown (no re-entry after a stop-loss)
    today = today_et()

    settings = get_settings()
    mode = settings.directional_mode
    # Reuse the capital value computed for the loss-limit check above — both
    # gates need a consistent view of capital, and avoiding a second fetch
    # also halves Alpaca round-trips in live mode.
    max_exposure = capital * Decimal(str(settings.max_total_exposure_pct))

    conviction_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    # high_conviction_only forces HIGH-only regardless of aggressive/selective mode
    # (the loss analysis showed MEDIUM is −$6,558 while HIGH is the only profitable
    # bucket — project_directional_loss_analysis). It filters conviction only; exit
    # aggressiveness still follows `mode`.
    allowed_conviction = (
        {"HIGH"} if (mode == "selective" or settings.high_conviction_only)
        else {"MEDIUM", "HIGH"}
    )
    to_execute = sorted(
        [d for d in decisions if d.action != "HOLD" and d.conviction in allowed_conviction],
        key=lambda d: (conviction_rank.get(d.conviction, 2), d.ticker),
    )[:3]

    # Evidence-based chop filter: after N failed breakouts today (entries that
    # peaked <chop_failed_peak_pct and closed at a loss — immediate reversals),
    # pause ALL new directional entries for chop_pause_minutes. A cluster means
    # the regime is choppy and momentum entries keep getting trapped (today
    # #64/#65/#66 each peaked <10% then reversed). No matter how fast we cut, we
    # bleed on every false breakout — so stop taking them.
    if to_execute and settings.chop_failed_breakout_limit > 0:
        fails = get_today_failed_breakouts(
            make_session_factory(), peak_pct_max=settings.chop_failed_peak_pct
        )
        if len(fails) >= settings.chop_failed_breakout_limit:
            resume_at = max(fails) + timedelta(minutes=settings.chop_pause_minutes)
            if datetime.now(UTC) < resume_at:
                log.info(
                    "directional_scan_skipped_chop",
                    failed_breakouts=len(fails),
                    resume_at_et=to_et(resume_at).strftime("%H:%M"),
                )
                await log_poster(
                    f"🌀 Chop filter: {len(fails)} failed breakouts today "
                    f"(entries reversing immediately) — pausing new entries until "
                    f"{to_et(resume_at):%H:%M} ET. Exits stay active."
                )
                to_execute = []  # skip new entries this scan; exits run separately

    for decision in to_execute:
        # Tiered MEDIUM-conviction cap (0 = unlimited). Re-query each iteration
        # since a previous trade in this loop may have incremented it.
        if decision.conviction == "MEDIUM" and settings.max_medium_trades_per_day > 0:
            current_counts = get_today_trade_count_by_conviction(make_session_factory())
            if current_counts.get("MEDIUM", 0) >= settings.max_medium_trades_per_day:
                log.info(
                    "directional_execute_skipped_medium_cap",
                    ticker=decision.ticker,
                    medium_today=current_counts.get("MEDIUM", 0),
                    limit=settings.max_medium_trades_per_day,
                )
                continue

        # Re-entry freshness gate (fix B): once N consecutive same-direction
        # trades have opened today, a further same-direction entry must look like
        # a FRESH leg (pullback from the extreme, or a new-extreme break with
        # volume) — not a late chase. The 3rd same-direction trade was 0-for-4
        # (−$5,198), always entering as the move was spent. Conviction is NOT an
        # exemption: two of those four losers were HIGH. A flip resets the streak.
        if settings.reentry_same_direction_limit > 0:
            streak_action, streak = get_today_directional_streak(make_session_factory())
            if streak_action == decision.action and streak >= settings.reentry_same_direction_limit:
                fresh = is_fresh_leg(
                    decision.action, decision.analysis,
                    pullback_range_frac=settings.reentry_pullback_range_frac,
                    fresh_volume_min=settings.reentry_fresh_volume_min,
                )
                if not fresh:
                    log.info(
                        "directional_execute_skipped_reentry_throttle",
                        ticker=decision.ticker, action=decision.action,
                        conviction=decision.conviction, same_direction_streak=streak,
                        reason="not_a_fresh_leg",
                    )
                    continue

        # ADX trend-strength gate (proactive chop filter): if ADX says there's
        # no trend to ride, momentum breakouts fail — skip the entry. Direct read
        # from price, so unlike the evidence-based filter it can refuse the FIRST
        # bad entry. ADX unavailable (early session) → no gate (fall through).
        adx = (decision.analysis or {}).get("adx")
        if adx is not None and float(adx) < settings.adx_block_below:
            log.info(
                "directional_execute_skipped_low_adx",
                ticker=decision.ticker, action=decision.action,
                adx=float(adx), threshold=settings.adx_block_below,
            )
            continue

        # 15-min per-ticker cooldown
        last_open = _last_trade_open.get(decision.ticker)
        now_ts = datetime.now(UTC)
        if last_open and (now_ts - last_open).total_seconds() < _TICKER_COOLDOWN_SECONDS:
            log.info(
                "directional_execute_skipped_ticker_cooldown",
                ticker=decision.ticker,
                minutes_since_last=int((now_ts - last_open).total_seconds() / 60),
            )
            continue

        # 30-min per-(ticker, action) cooldown — blocks same-side re-entry
        # (e.g., two consecutive BUY_CALLs on SPY). Direction flips still go
        # through under the per-ticker cooldown alone.
        action_key = (decision.ticker, decision.action)
        last_action_open = _last_trade_open_by_action.get(action_key)
        if (
            last_action_open
            and (now_ts - last_action_open).total_seconds() < _SAME_ACTION_COOLDOWN_SECONDS
        ):
            log.info(
                "directional_execute_skipped_same_action_cooldown",
                ticker=decision.ticker,
                action=decision.action,
                minutes_since_last=int((now_ts - last_action_open).total_seconds() / 60),
            )
            continue

        # Exposure cap: deploy the remaining budget (max_exposure - deployed).
        # No per-trade fraction — the full remaining budget is the position size.
        factory = make_session_factory()
        with factory() as session:
            deployed = directional_deployed_usd(session)
        available = max_exposure - deployed
        if available <= Decimal("0"):
            log.info(
                "directional_execute_skipped_exposure_cap",
                deployed=float(deployed),
                cap=float(max_exposure),
            )
            continue

        # Study mode: post the broker-ready signal but place NO order. Reached only
        # after every quality/throttle gate above has passed (freshness, ADX,
        # cooldowns) — so the signal fires exactly when the engine WOULD have
        # traded. Update the cooldown trackers as if a trade opened, so repeat
        # scans don't re-post the same signal. The exposure cap never binds here
        # (nothing is ever deployed), which is why this sits after it.
        if settings.directional_signals_only:
            _last_trade_open[decision.ticker] = datetime.now(UTC)
            _last_trade_open_by_action[action_key] = datetime.now(UTC)
            log.info(
                "directional_signal_only_posted",
                ticker=decision.ticker, action=decision.action,
                conviction=decision.conviction, strike=str(decision.strike),
            )
            # Record a shadow trade so score_shadow_signals can track this
            # signal's hypothetical P&L (forward read on signal quality; no
            # capital risked). Best-effort — never blocks the signal post.
            try:
                await record_shadow_signal(decision, mode=mode, today=today)
            except Exception as e:  # noqa: BLE001
                log.warning("shadow_record_failed", ticker=decision.ticker, error=str(e))
            await signal_poster(format_directional_signal(decision, today=today, mode=mode))
            continue

        # The pre-emptive "setup forming" alert was already posted earlier (when
        # this was a near-miss); here we just execute and confirm. On a fill →
        # "model entered"; on a skip → a brief deduped notice (per ticker+action
        # at 30 min) so #signals isn't spammed.
        try:
            result = await execute_directional_signal(decision, mode=mode, capital_usd=available)
            if result.executed and result.trade_id is not None:
                _last_trade_open[decision.ticker] = datetime.now(UTC)
                _last_trade_open_by_action[action_key] = datetime.now(UTC)
                entry_premium = result.entry_premium or Decimal("0")
                total_cost = (entry_premium * 100 * result.qty).quantize(Decimal("0.01"))
                combined = format_entry_combined(
                    decision,
                    today=today,
                    mode=mode,
                    trade_id=result.trade_id,
                    qty=result.qty,
                    occ=result.occ or "",
                    entry_premium=entry_premium,
                    total_cost=total_cost,
                )
                await signal_poster(combined)
            elif not result.executed:
                log.info(
                    "directional_execute_skipped",
                    ticker=decision.ticker,
                    reason=result.reason,
                )
                sig_key = (decision.ticker, decision.action)
                last_sig = _last_signal_posted.get(sig_key)
                if not last_sig or (datetime.now(UTC) - last_sig).total_seconds() >= _SIGNAL_DEDUP_SECONDS:
                    opt = "CALL" if decision.action == "BUY_CALL" else "PUT"
                    await signal_poster(
                        f"⚠️ **{decision.ticker} {opt} — model did NOT enter.**\n"
                        f"Reason: {result.reason}.\n"
                        f"_Setup was valid; enter manually if you still want it._"
                    )
                    _last_signal_posted[sig_key] = datetime.now(UTC)
        except Exception as e:  # noqa: BLE001
            log.error(
                "directional_execute_error",
                ticker=decision.ticker,
                error=str(e),
                error_type=type(e).__name__,
            )
            await log_poster(
                f"⚠️ Directional execute failed for {decision.ticker}: "
                f"`{type(e).__name__}: {e}`"
            )


# ----------------- directional exit monitor -----------------


async def _directional_exit_job(
    *,
    signal_poster: Poster,
    trade_poster: Poster = _noop_poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
    force: bool = False,
) -> None:
    """Check open directional positions; post exits to #signals + close detail to #trades."""
    # Do NOT skip when paused — pausing blocks new entries, not exit monitoring.
    # Open positions still need stop-loss and force-close protection.

    if not force:
        try:
            clock = await clock_fetcher()
        except Exception as e:  # noqa: BLE001
            log.warning("directional_exit_clock_failed", error=str(e))
            return
        if not clock.is_open:
            log.info("directional_exit_skipped_closed", next_open=str(clock.next_open))
            return

    try:
        results = await run_directional_exit_monitor(force_close=force or None)
    except Exception as e:  # noqa: BLE001
        log.error(
            "directional_exit_monitor_failed",
            error=str(e),
            error_type=type(e).__name__,
        )
        await log_poster(
            f"⚠️ Directional exit monitor failed: `{type(e).__name__}: {e}`"
        )
        return

    for r in results:
        combined_text = r.get("combined_text")
        if r.get("status") == "scaled_out":
            await signal_poster(format_scale_out(r))
        elif combined_text:
            await signal_poster(combined_text)  # one message to #signals
            await _post_trade_closed(trade_poster, r.get("trade_id"))
        elif r.get("error_text"):
            await log_poster(r["error_text"])


async def _shadow_score_job(
    *,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
    force: bool = False,
) -> None:
    """Score open directional shadow trades (signals-only P&L tracker).

    Marks each open shadow to market and closes on PT/stop/force-close — no
    orders, no capital. On the end-of-day force pass, posts the win-rate/P&L
    summary by conviction so we can see whether HIGH-conviction signals clear
    the ~43% break-even bar. Only registered when directional_signals_only=True.
    """
    if not force:
        try:
            clock = await clock_fetcher()
        except Exception as e:  # noqa: BLE001
            log.warning("shadow_score_clock_failed", error=str(e))
            return
        if not clock.is_open:
            return
    try:
        results = await score_shadow_signals(force_close=force or None)
    except Exception as e:  # noqa: BLE001
        log.error("shadow_score_failed", error=str(e), error_type=type(e).__name__)
        return
    closed = [r for r in results if r.get("status") == "closed"]
    # On the end-of-day force pass, once everything is settled, post the summary.
    if force and closed:
        summary = shadow_summary()
        if summary:
            await log_poster(summary)


async def _trailing_stop_tick_job(
    *,
    signal_poster: Poster,
    trade_poster: Poster = _noop_poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Fast 30-sec trailing stop tick — peak update, scale-out, hard stop only.

    Lightweight version of the exit monitor that runs every 30 seconds during
    RTH. No indicators, no LLM. Just price-based trailing stop ratchet and
    partial scale-out at each profit tier. Skips silently when market is closed
    or there are no open positions. All network calls have hard timeouts to
    prevent any single tick from hanging and blocking subsequent firings.
    """
    try:
        clock = await asyncio.wait_for(clock_fetcher(), timeout=5.0)
    except Exception:  # noqa: BLE001
        return  # silent fail (timeout or transient) — next tick will retry
    if not clock.is_open:
        return

    try:
        results = await asyncio.wait_for(run_trailing_stop_tick(), timeout=20.0)
    except Exception as e:  # noqa: BLE001
        log.warning("trailing_stop_tick_failed", error=str(e))
        return

    for r in results:
        if r.get("status") == "scaled_out":
            await signal_poster(format_scale_out(r))
        elif r.get("combined_text"):
            await signal_poster(r["combined_text"])
            await _post_trade_closed(trade_poster, r.get("trade_id"))


async def _post_trade_closed(trade_poster: Poster, trade_id) -> None:
    """Post the full closed-trade detail to #trades (fail-open)."""
    if not trade_id:
        return
    try:
        from trademaster.db import get_trade_detail
        from trademaster.reporting import format_trade_closed
        detail = get_trade_detail(make_session_factory(), trade_id)
        if detail:
            await trade_poster(format_trade_closed(detail))
    except Exception as e:  # noqa: BLE001
        log.warning("trade_closed_report_failed", trade_id=trade_id, error=str(e))


# ----------------- same-day condor settlement -----------------


async def _condor_settlement_job(
    *,
    trade_poster: Poster,
    log_poster: Poster = _noop_poster,
) -> None:
    """Book intrinsic settlement for any 0DTE condor that expired today.

    Runs just after the 16:00 bell (and before the daily summary) because the MLEG
    close frequently doesn't fill at expiry — otherwise the position sits open until
    the next daemon start, which on a Friday is a whole weekend/holiday away. Settled
    P&L → #trades; anything it can't settle → #logs. The next-morning reconcile still
    runs as a backstop, so a miss here is caught, not lost."""
    if get_state().is_paused():
        log.info("condor_settlement_skipped_paused")
        return
    try:
        from trademaster.reconciler import (
            liquidate_assignment_residue,
            settle_expired_condors,
        )
        results = await settle_expired_condors()
        # An ITM short leg assigns into an equity position that booking P&L doesn't
        # clear; flatten it now so it can't tie up buying power into the next session.
        results += await liquidate_assignment_residue()
    except Exception as e:  # noqa: BLE001
        log.error("condor_settlement_failed", error=str(e), error_type=type(e).__name__)
        await log_poster(f"⚠️ Condor settlement failed: `{type(e).__name__}: {e}`")
        return
    for line in results:
        if line.startswith("✅"):
            await trade_poster(line)
        else:
            await log_poster(line)


async def _condor_eod_logs_job(*, log_poster: Poster = _noop_poster) -> None:
    """One-line end-of-day condor P&L → #logs: today + week-to-date + buffer to the
    weekly loss-halt. Runs after settlement (16:03) so today's result is booked.
    Skips silently on weeks with no condor activity at all (nothing to report)."""
    settings = get_settings()
    sf = make_session_factory()
    strat = (STRATEGY_NAME_CONDOR,)
    today = get_today_realized_pnl(sf, strategies=strat)
    week = get_this_week_realized_pnl(sf, strategies=strat)
    if today == 0 and week == 0:
        log.info("condor_eod_no_activity")
        return

    # On a no-trade day (nothing realized today) the leading "today $+0" reads like a
    # fresh fill when the carried-forward week total is non-zero. Say "no trade today"
    # explicitly so a stand-aside day can't be mistaken for a re-report of the last win.
    today_part = (
        "no trade today (stood aside)" if today == 0
        else f"today ${float(today):+,.0f}"
    )
    line = f"📊 **Condor EOD** — {today_part} · week-to-date ${float(week):+,.0f}"
    if settings.condor_weekly_loss_limit_pct > 0:
        limit = settings.trading_capital_usd * settings.condor_weekly_loss_limit_pct
        buffer = limit + week  # weekly halt trips when week <= -limit
        if buffer <= 0:
            line += f" · ⛔ weekly halt tripped (limit −${float(limit):,.0f}, paused until Mon)"
        else:
            line += f" · ${float(buffer):,.0f} buffer before the −${float(limit):,.0f} weekly halt"
    await log_poster(line)


# ----------------- daily / weekly #trades summaries -----------------


async def _settlement_spot(expiry_d) -> float | None:
    """The ~4pm settlement price for an expiry day, for projecting an unbooked condor.

    The day-end reports run ~16:05, when the DAILY bar isn't published yet, so use
    the last intraday close. Fall back to the daily bar (a rare prior-day expiry,
    or an evening re-run). Shared by the daily and weekly summaries so both project
    an unsettled condor the same way instead of dropping it from the net.
    """
    from trademaster.reconciler import _underlying_close_on
    from trademaster.timeutils import to_et

    try:
        bars = await alpaca_client.get_recent_bars("SPY", timeframe_minutes=5, limit=80)
        if bars and to_et(bars[-1].timestamp).date() == expiry_d:
            return float(bars[-1].close)
    except Exception:  # noqa: BLE001 — projection is best-effort
        pass
    return await _underlying_close_on(expiry_d)


async def _condor_outcomes(sf, *, start, end) -> list[dict]:
    """Condor outcomes for a window, projecting any not yet booked by the reconciler."""
    from datetime import date as _date

    from trademaster.db import get_condor_trades
    from trademaster.reporting import build_condor_outcome

    outcomes = []
    for c in get_condor_trades(sf, start=start, end=end):
        spot = None
        if c.get("closed_at") is None:  # held to expiry → project from the close
            exp = c.get("expiry")
            try:
                d = (_date.fromisoformat(exp) if exp
                     else (c["opened_at"].date() if c.get("opened_at") else None))
            except (ValueError, TypeError):
                d = None
            if d is not None:
                spot = await _settlement_spot(d)
        outcomes.append(build_condor_outcome(c, spot))
    return outcomes


async def _parallel_book_block(sf, *, start, end, period: str) -> str:
    """The virtual parallel condor book's block for a summary window ("" when off).

    See Settings.condor_parallel_capital_usd: no orders, every real condor re-booked
    at condor_parallel_contracts. Only condors on/after condor_parallel_start count.
    """
    from datetime import UTC, datetime

    from trademaster.db import day_bounds_utc
    from trademaster.reporting import format_parallel_book

    settings = get_settings()
    if settings.condor_parallel_capital_usd <= 0:
        return ""
    book_start = settings.condor_parallel_start
    book_start_utc = (day_bounds_utc(book_start)[0] if book_start
                      else datetime(2000, 1, 1, tzinfo=UTC))
    if book_start_utc >= end:
        return ""
    period_outcomes = await _condor_outcomes(sf, start=max(start, book_start_utc), end=end)
    if not period_outcomes:
        return ""
    since_outcomes = await _condor_outcomes(sf, start=book_start_utc, end=end)
    return format_parallel_book(
        period_outcomes, since_outcomes, period=period,
        capital=float(settings.condor_parallel_capital_usd),
        contracts=settings.condor_parallel_contracts,
        since=book_start.isoformat() if book_start else "start")


async def _daily_summary_job(*, trade_poster: Poster, log_poster: Poster = _noop_poster) -> None:
    """End-of-day breakdown → #trades: the day's closed directional trades PLUS any
    0DTE iron condor traded today. A condor held to expiry isn't booked until the
    next-morning reconcile, so we project its expiry outcome (read-only) instead of
    omitting it — the report reflects reality even when the credit lands tomorrow."""
    try:
        from trademaster.db import day_bounds_utc, get_closed_directional_trades
        from trademaster.reporting import format_condor_summary, format_trades_summary
        start, end = day_bounds_utc()
        sf = make_session_factory()
        trades = get_closed_directional_trades(sf, start=start, end=end)
        outcomes = await _condor_outcomes(sf, start=start, end=end)

        parts = []
        if trades:
            parts.append(format_trades_summary(
                trades, title="Daily Trade Summary", period=today_et().isoformat()))
        if outcomes:
            parts.append(format_condor_summary(outcomes, period=today_et().isoformat()))
            book = await _parallel_book_block(
                sf, start=start, end=end, period=today_et().isoformat())
            if book:
                parts.append(book)
        if not parts:
            return  # silent on no-trade days
        await trade_poster("\n\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log.warning("daily_summary_failed", error=str(e))
        await log_poster(f"⚠️ Daily summary failed: `{type(e).__name__}: {e}`")


async def _weekly_summary_job(*, trade_poster: Poster, log_poster: Poster = _noop_poster) -> None:
    """Friday EOD tabular breakdown of the week's closed trades → #trades.

    Covers the condor as well as directional. It used to query directional ONLY,
    so once directional went signals-only (2026-09-04) every Friday reported
    "No trades" on weeks the condor actually traded — e.g. week of 09-21 posted
    "No trades" against +$2,968 realized.
    """
    try:
        from trademaster.db import get_closed_directional_trades, week_bounds_utc
        from trademaster.reporting import format_condor_summary, format_trades_summary
        start, end = week_bounds_utc()
        sf = make_session_factory()
        period = f"week of {start.date().isoformat()}"
        trades = get_closed_directional_trades(sf, start=start, end=end)
        outcomes = await _condor_outcomes(sf, start=start, end=end)

        parts = []
        if trades:
            parts.append(format_trades_summary(
                trades, title="Weekly Trade Summary", period=period))
        if outcomes:
            parts.append(format_condor_summary(outcomes, period=period))
            book = await _parallel_book_block(sf, start=start, end=end, period=period)
            if book:
                parts.append(book)
        if not parts:
            # Unlike the daily job we do NOT go silent: a week with nothing at all
            # means the daemon or the strategy was down, which is worth saying.
            parts.append(format_trades_summary(
                [], title="Weekly Trade Summary", period=period))
        await trade_poster("\n\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log.warning("weekly_summary_failed", error=str(e))
        await log_poster(f"⚠️ Weekly summary failed: `{type(e).__name__}: {e}`")


# ----------------- iron-condor strategist -----------------


async def _iron_condor_entry_job(
    *,
    signal_poster: Poster,
    trade_poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Strategist run. Manual instructions → #signals; execution telem → #trades."""
    state = get_state()
    if state.is_condor_paused():
        log.info("iron_condor_skipped_paused", paused_until=str(state.condor_paused_until))
        return

    # Condor WEEKLY loss-halt (condor pool only). Checked before the once-daily
    # entry: if this week's realized condor P&L has breached the limit, pause the
    # condor until Monday (directional keeps trading). A single max-loss day can't
    # be capped here — defined risk is on before this runs — but it stops further
    # entries for the rest of the week after a bad day.
    settings = get_settings()
    # Event blackout: stand the condor aside on scheduled high-impact days
    # (FOMC/CPI/NFP). This gate lives here in the CONDOR entry job — the directional
    # scan has its own copy — because the two run independently (the condor was NOT
    # covered by the scan's check, so it traded 2026-09-16 FOMC despite the blackout).
    # Distinct event name so a condor skip is unambiguous in the journal.
    if settings.enable_event_blackout:
        # The calendar is hand-maintained and ends at a fixed date. Past that it
        # returns None for every day, so the blackout reads as ON while doing
        # nothing — the same silent shape as the 09-16 FOMC miss. Say so daily.
        gaps = coverage_gaps(today_et())
        if gaps:
            detail = ", ".join(f"**{n}** (last {d:%Y-%m-%d})" for n, d in gaps)
            log.error(
                "event_blackout_calendar_expired",
                lapsed=[n for n, _ in gaps], coverage_end=str(coverage_end()),
            )
            await log_poster(
                f"⚠️ **Event blackout is ENABLED but its calendar has RUN OUT** for: "
                f"{detail}. Those days are **no longer being skipped** — add the new "
                f"dates to `_BLACKOUT_DATES` in trademaster/event_calendar.py."
            )
        blackout_event = is_blackout_day(today_et())
        if blackout_event:
            log.info("condor_entry_skipped_event_blackout", blackout=blackout_event)
            await log_poster(
                f"📅 Condor stands aside today — **{blackout_event}** (event blackout). "
                f"No entry; resumes next non-event session."
            )
            return

    if settings.condor_weekly_loss_limit_pct > 0:
        limit = settings.trading_capital_usd * settings.condor_weekly_loss_limit_pct
        weekly = get_this_week_realized_pnl(
            make_session_factory(), strategies=(STRATEGY_NAME_CONDOR,)
        )
        if weekly <= -limit:
            days_until_monday = (7 - today_et().weekday()) % 7 or 7
            state.pause_condor(hours=days_until_monday * 24)
            pct = float(-weekly / settings.trading_capital_usd * 100)
            await log_poster(
                f"🛑 Condor weekly loss limit hit: **${float(weekly):.0f}** "
                f"({pct:.0f}% of ${float(settings.trading_capital_usd):.0f} pool, "
                f"limit ${float(limit):.0f}). Condor paused until Monday "
                f"(directional unaffected)."
            )
            log.warning(
                "condor_weekly_loss_limit_hit",
                weekly=float(weekly), limit=float(limit),
                pool=float(settings.trading_capital_usd),
            )
            return

    try:
        clock = await clock_fetcher()
    except Exception as e:  # noqa: BLE001
        log.warning("iron_condor_clock_failed", error=str(e))
        return

    if not clock.is_open:
        log.info("iron_condor_skipped_closed", next_open=str(clock.next_open))
        return
    market_hours.note_clock(clock)  # half days: today's real close

    # Deterministic VRP condor (LLM-free) is the default brain, matching the
    # directional side's deterministic_engine flag. Flip the flag to fall back
    # to the legacy LLM strategist.
    deterministic = get_settings().deterministic_engine
    strategist_fn = run_deterministic_condor if deterministic else run_iron_condor_strategist
    try:
        _signal, signals_text, trade_text = await strategist_fn()
    except Exception as e:  # noqa: BLE001
        log.error(
            "iron_condor_strategist_failed",
            deterministic=deterministic,
            error=str(e),
            error_type=type(e).__name__,
        )
        await log_poster(
            f"⚠️ Iron-condor strategist failed: `{type(e).__name__}: {e}`"
        )
        return

    if signals_text:
        await signal_poster(signals_text)
    if trade_text:
        await trade_poster(trade_text)


# ----------------- iron-condor exit monitor -----------------


async def _condor_tier1_job(
    *,
    signal_poster: Poster,
    trade_poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """TIER-1 spot poll (every condor_tier1_seconds). Escalates to the full
    tier-2 sweep only when SPY is actually near a short strike.

    Cheap by construction: no open condor → no API call at all; otherwise ONE
    spot quote and no option chain. Tier-2's own cron still runs independently
    as the safety net, so a tier-1 failure can only cost precision, never an
    exit.
    """
    if get_state().is_paused():
        return
    try:
        clock = await clock_fetcher()
        if not clock.is_open:
            return
        market_hours.note_clock(clock)
    except Exception as e:  # noqa: BLE001 — tier-1 is best-effort
        log.warning("condor_tier1_clock_failed", error=str(e))
        return

    try:
        hit = await spot_near_any_open_condor()
    except Exception as e:  # noqa: BLE001
        log.warning("condor_tier1_probe_failed", error=str(e))
        return
    if hit is None:
        return

    log.info("condor_tier1_escalating", **hit)
    await _iron_condor_exit_job(
        signal_poster=signal_poster,
        trade_poster=trade_poster,
        log_poster=log_poster,
        clock_fetcher=clock_fetcher,
    )


async def _iron_condor_exit_job(
    *,
    signal_poster: Poster,
    trade_poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
    force: bool = False,
    now: datetime | None = None,
) -> None:
    """Sweep open IC positions; post exit instructions + trade telemetry."""
    if get_state().is_paused():
        log.info("exit_monitor_skipped_paused")
        return
    # `force` skips the clock call, but on a 13:00 half day the 15:50 safety net
    # lands hours after the bell — the 0DTE legs have expired; nothing to close.
    if force:
        et = to_et(now or datetime.now(UTC))
        close = market_hours.session_close(et.date())
        if et.time() >= close:
            log.info("exit_monitor_skipped_after_close", close=close.isoformat())
            return

    if not force:
        try:
            clock = await clock_fetcher()
        except Exception as e:  # noqa: BLE001
            log.warning("exit_monitor_clock_failed", error=str(e))
            return
        if not clock.is_open:
            log.info("exit_monitor_skipped_closed", next_open=str(clock.next_open))
            return
        market_hours.note_clock(clock)  # half days: force-close at close − 15m

    try:
        results = await run_exit_monitor(force_close=force or None)
    except Exception as e:  # noqa: BLE001
        log.error(
            "exit_monitor_failed",
            error=str(e),
            error_type=type(e).__name__,
        )
        # Throttle: an unexpected sweep-level failure repeats every 5 min until
        # resolved — journal it every time, but only re-post to #logs periodically.
        if _should_post_ic_exit_error(f"job:{type(e).__name__}", datetime.now(UTC)):
            await log_poster(f"⚠️ Exit monitor failed: `{type(e).__name__}: {e}`")
        return

    for r in results:
        signal_text = r.get("signal_text")
        trade_text = r.get("trade_text")
        error_text = r.get("error_text")
        if signal_text:
            await signal_poster(signal_text)
        if trade_text:
            await trade_poster(trade_text)
        # Per-trade errors (stuck order, unfilled close, intent mismatch) go to
        # #logs, deduped by signature so a persistent condition alerts once.
        if error_text and _should_post_ic_exit_error(
            r.get("error_sig") or error_text, datetime.now(UTC)
        ):
            await log_poster(error_text)


# ----------------- end-of-day trade health check -----------------


async def _trade_health_check_job(
    *,
    log_poster: Poster = _noop_poster,
) -> None:
    """Run scripts/trade_health_check.py after close; post any findings to #logs.

    Invoked as a subprocess (the script is built for cron: empty stdout +
    exit 0 = clean/silent, a markdown report + exit 1 = issues found). The
    script advances its own watermark, so each run only re-checks trades
    closed since the previous run. A non-0/1 return code is a script-level
    crash, surfaced to #logs.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(_HEALTH_CHECK_SCRIPT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(PROJECT_ROOT),
        )
        out, err = await proc.communicate()
    except Exception as e:  # noqa: BLE001
        log.error(
            "trade_health_check_job_failed",
            error=str(e),
            error_type=type(e).__name__,
        )
        await log_poster(f"⚠️ Trade health check failed to run: `{type(e).__name__}: {e}`")
        return

    report = out.decode().strip()
    if proc.returncode not in (0, 1):
        log.error(
            "trade_health_check_crashed",
            rc=proc.returncode,
            stderr=err.decode()[:1000],
        )
        await log_poster(
            f"⚠️ Trade health check crashed (rc={proc.returncode}): "
            f"`{err.decode().strip()[:300] or 'no stderr'}`"
        )
        return

    if report:
        await log_poster(report)
    else:
        log.info("trade_health_check_clean")


async def _equities_scan_job(
    *,
    stock_signal_poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """ALERT-ONLY equities scan: run the trend engine over the separate equities
    watchlist and post plain-language buy-call/buy-put signals to #stock-signals.
    NEVER executes — fully isolated from the SPY condor/trend strategies."""
    from agents.equities.scanner import (
        actionable_changed, format_equities_signal, run_equities_scan,
        write_signals_snapshot,
    )
    try:
        clock = await clock_fetcher()
        if not clock.is_open:
            log.info("equities_scan_skipped_closed")
            return
    except Exception as e:  # noqa: BLE001 — proceed; per-ticker fetch is fail-open
        log.warning("equities_scan_clock_failed", error=str(e))
    try:
        decisions = await run_equities_scan()
    except Exception as e:  # noqa: BLE001
        log.warning("equities_scan_failed", error=str(e))
        await log_poster(f"equities scan failed: {e}")
        return
    write_signals_snapshot(decisions)  # current-state file for the Mission Control dashboard
    posted = 0
    high_only = get_settings().high_conviction_only
    for d in decisions:
        if not actionable_changed(d):
            continue
        if high_only and d.conviction != "HIGH":
            log.info("equities_signal_skipped_low_conviction",
                     ticker=d.ticker, conviction=d.conviction)
            continue
        price = (d.analysis or {}).get("spy_price")  # key name is legacy; holds the ticker price
        try:
            await stock_signal_poster(format_equities_signal(d, price=price))
            posted += 1
        except Exception as e:  # noqa: BLE001
            log.warning("equities_signal_post_failed", ticker=d.ticker, error=str(e))
    log.info("equities_scan_complete", n_decisions=len(decisions), posted=posted)


# ----------------- stock-options engine (self-hosted LLM) -----------------


async def _stock_options_entry_job(
    *,
    poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Entry scan for the stock-options engine (own $10k pool; condor untouched)."""
    if get_state().is_paused():
        return
    try:
        clock = await clock_fetcher()
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_clock_failed", error=str(e))
        return
    if not clock.is_open:
        return
    market_hours.note_clock(clock)
    from agents.stock_options.engine import run_entry_scan
    try:
        results = await run_entry_scan(poster=poster, log_poster=log_poster)
    except Exception as e:  # noqa: BLE001
        log.error("stock_opt_entry_failed", error=str(e), error_type=type(e).__name__)
        await log_poster(f"⚠️ Stock-options entry scan failed: `{type(e).__name__}: {e}`")
        return
    if any(r.get("status") == "model_error" for r in results):
        await log_poster("⚠️ Stock options: the self-hosted model did not answer — "
                         "no trades this scan.")
    log.info("stock_opt_entry_scan", results=results)


async def _stock_options_exit_job(
    *,
    poster: Poster,
    log_poster: Poster = _noop_poster,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Exit sweep: watches the model's own plan levels every run and runs its review
    when the model's chosen review interval is due."""
    try:
        clock = await clock_fetcher()
    except Exception as e:  # noqa: BLE001
        log.warning("stock_opt_clock_failed", error=str(e))
        return
    if not clock.is_open:
        return
    market_hours.note_clock(clock)
    from agents.stock_options.engine import run_exit_sweep
    try:
        results = await run_exit_sweep(poster=poster, log_poster=log_poster)
    except Exception as e:  # noqa: BLE001
        log.error("stock_opt_exit_failed", error=str(e), error_type=type(e).__name__)
        await log_poster(f"⚠️ Stock-options exit sweep failed: `{type(e).__name__}: {e}`")
        return
    if results:
        log.info("stock_opt_exit_sweep", results=results)


async def _option_quote_recorder_job(
    *, clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Every 15 min in RTH: save the watchlist's option chains (bid/ask history)."""
    try:
        if not (await clock_fetcher()).is_open:
            return
    except Exception:  # noqa: BLE001
        return
    from agents.stock_options.engine import record_quotes_pass
    try:
        log.info("option_quotes_recorded", counts=await record_quotes_pass())
    except Exception as e:  # noqa: BLE001
        log.warning("option_quote_recorder_failed", error=str(e))


def make_scheduler(
    *,
    research_poster: Poster,
    signal_poster: Poster,
    trade_poster: Poster,
    log_poster: Poster | None = None,
    enable_iron_condor: bool | None = None,
    stock_signal_poster: Poster | None = None,
) -> AsyncIOScheduler:
    """Build an AsyncIOScheduler with all standing jobs registered.

    Errors caught by individual jobs route to `log_poster` if provided
    (defaults to a no-op for tests that don't care).
    IC jobs are omitted unless `enable_iron_condor=True` (or ENABLE_IRON_CONDOR=true in env).
    """
    log_post = log_poster or _noop_poster
    if enable_iron_condor is None:
        enable_iron_condor = get_settings().enable_iron_condor

    # Condor-alerts-only Discord mode: keep every job RUNNING but route the
    # NON-condor jobs' Discord posts to a no-op, so only iron-condor alerts reach
    # Discord. The condor jobs below keep the real posters. #logs (errors + condor
    # EOD) is always kept. Reversible via the config flag; no code change.
    _condor_only = get_settings().condor_alerts_only
    # Master switch for the whole directional apparatus: the scan, the shadow
    # scorer, the intraday manual-signal scan, and the exit/trailing monitors.
    # The exits used to be registered unconditionally as a safety net for open
    # positions, but they are gated on the same flag now — with the engine off
    # nothing can open, so there is nothing to close, and flipping the flag back
    # on restores the engine and its exits together.
    _directional_on = get_settings().enable_directional
    nc_signal = _noop_poster if _condor_only else signal_poster
    nc_trade = _noop_poster if _condor_only else trade_poster
    nc_research = _noop_poster if _condor_only else research_poster
    nc_stock = _noop_poster if _condor_only else stock_signal_poster

    scheduler = AsyncIOScheduler(timezone=PREMARKET_TZ)

    # #research posts (pre-market briefing + mid-day/close market analysis) are
    # gated behind enable_research — off = no #research notifications, no analysis LLM.
    if get_settings().enable_research:
        scheduler.add_job(
            _premarket_job,
            CronTrigger(day_of_week="mon-fri", hour=8, minute=0, timezone=PREMARKET_TZ),
            kwargs={"research_poster": nc_research, "log_poster": log_post},
            id="premarket_briefing",
            replace_existing=True,
            misfire_grace_time=900,
        )

    # RTH is 9:30-16:00 ET. The cron fires every 15 min from 9:00-15:45 to
    # be permissive; the in-job Alpaca clock check is authoritative for
    # holidays and early-close days. Part of the directional apparatus (it
    # produces manual SPY call/put signals), so it follows the same flag.
    if _directional_on:
        scheduler.add_job(
            _intraday_scan_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour="9-15",
                minute="0,15,30,45",
                timezone=PREMARKET_TZ,
            ),
            kwargs={"signal_poster": nc_signal, "log_poster": log_post},
            id="intraday_scan",
            replace_existing=True,
            misfire_grace_time=120,
        )

    # Directional fallback scan — every 15 min during RTH.
    # Real-time triggers come from the WebSocket stream (alpaca_stream.py).
    # This fallback catches slow-building setups and guards against stream gaps.
    # SPY 0DTE timing is critical — 15 min ensures no setup is missed between surges.
    # Suppressed entirely when the directional engine is disabled (condor-only mode).
    if _directional_on:
        scheduler.add_job(
            _directional_scan_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour="9-15",
                minute="0,15,30,45",
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": nc_signal,
                "trade_poster": nc_trade,
                "log_poster": log_post,
            },
            id="directional_scan",
            replace_existing=True,
            misfire_grace_time=300,
        )

        # Shadow P&L scorer (signals-only study mode only). Marks open shadow
        # trades to market every 5 min (10:00–15:45 ET), then a 15:55 force pass
        # closes any survivors and posts the win-rate/P&L-by-conviction summary.
        if get_settings().directional_signals_only:
            scheduler.add_job(
                _shadow_score_job,
                CronTrigger(
                    day_of_week="mon-fri", hour="10-15",
                    minute="0,5,10,15,20,25,30,35,40,45",
                    timezone=PREMARKET_TZ,
                ),
                kwargs={"log_poster": log_post},
                id="shadow_score",
                replace_existing=True,
                misfire_grace_time=120,
            )
            scheduler.add_job(
                _shadow_score_job,
                CronTrigger(
                    day_of_week="mon-fri", hour=15, minute=55, timezone=PREMARKET_TZ
                ),
                kwargs={"log_poster": log_post, "force": True},
                id="shadow_score_force",
                replace_existing=True,
                misfire_grace_time=120,
            )

    # #research market analysis — exactly two LLM updates a day (plus the 8 AM
    # pre-market briefing above). One mid-day read of the tape at 12:30 ET and
    # one closing wrap with tomorrow's outlook at 16:05 ET (after the bell).
    if get_settings().enable_research:
        scheduler.add_job(
            _market_analysis_job,
            CronTrigger(day_of_week="mon-fri", hour=12, minute=30, timezone=PREMARKET_TZ),
            kwargs={
                "research_poster": nc_research,
                "log_poster": log_post,
                "mode": "intraday",
            },
            id="research_midday",
            replace_existing=True,
            misfire_grace_time=900,
        )
        scheduler.add_job(
            _market_analysis_job,
            CronTrigger(day_of_week="mon-fri", hour=16, minute=5, timezone=PREMARKET_TZ),
            kwargs={
                "research_poster": nc_research,
                "log_poster": log_post,
                "mode": "close",
            },
            id="research_close",
            replace_existing=True,
            misfire_grace_time=900,
        )

    # Directional exit monitor — every MINUTE during RTH (9:00–15:59 ET).
    # Tightened from every-5-min on 2026-06-05: the LLM hold/sell decision is
    # time-sensitive on 0DTE, so it shouldn't wait up to 5 min between checks.
    # The 30-sec trailing_stop_tick still handles mechanical stops/scale-outs
    # between these LLM passes. coalesce + max_instances guard against a slow
    # LLM run overlapping the next minute.
    if _directional_on:
        scheduler.add_job(
            _directional_exit_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour="9-15",
                minute="*",
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": nc_signal,
                "trade_poster": nc_trade,
                "log_poster": log_post,
            },
            id="directional_exit",
            replace_existing=True,
            misfire_grace_time=60,
            max_instances=2,
            coalesce=True,
        )

        # Safety net: re-run at 15:50 ET so any 0DTE position that failed to close
        # at 15:45 gets one final attempt. force=False — market is still open at
        # 15:50 so clock check passes, and per-trade expiry==today guard still
        # applies so weekly positions are never touched.
        scheduler.add_job(
            _directional_exit_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour=15,
                minute=50,
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": nc_signal,
                "trade_poster": nc_trade,
                "log_poster": log_post,
            },
            id="directional_0dte_final_close",
            replace_existing=True,
            misfire_grace_time=120,
        )

    # End-of-day trade health check — 16:15 ET Mon-Fri, after the 16:00 close
    # so closed_at and final extra fields are persisted. Scans trades closed
    # since the last run for silent-failure patterns; posts to #logs only if
    # something is found. misfire_grace_time is generous — it's a non-urgent
    # diagnostic that's fine to run late (e.g. after a daemon restart).
    scheduler.add_job(
        _trade_health_check_job,
        CronTrigger(
            day_of_week="mon-fri",
            hour=16,
            minute=15,
            timezone=PREMARKET_TZ,
        ),
        kwargs={"log_poster": log_post},
        id="trade_health_check",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Same-day condor settlement — 16:03 ET Mon-Fri (after the 16:00 bell, BEFORE
    # the daily summary at 16:05, so that report shows the real settled P&L instead
    # of a projection). Books any 0DTE condor whose MLEG close didn't fill at expiry.
    scheduler.add_job(
        _condor_settlement_job,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=3, timezone=PREMARKET_TZ),
        kwargs={"trade_poster": trade_poster, "log_poster": log_post},
        id="condor_settlement",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Condor end-of-day P&L one-liner → #logs, 16:06 ET Mon-Fri (after settlement
    # books today's result). Today + week-to-date + buffer to the weekly loss-halt.
    scheduler.add_job(
        _condor_eod_logs_job,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=6, timezone=PREMARKET_TZ),
        kwargs={"log_poster": log_post},
        id="condor_eod_logs",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Daily trade summary — 16:05 ET Mon-Fri (after the 16:00 close, before the
    # health check) → tabular breakdown of the day's closed trades to #trades.
    scheduler.add_job(
        _daily_summary_job,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=5, timezone=PREMARKET_TZ),
        kwargs={"trade_poster": trade_poster, "log_poster": log_post},
        id="daily_trade_summary",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Weekly trade summary — Friday 16:10 ET → the full week's trades to #trades.
    scheduler.add_job(
        _weekly_summary_job,
        CronTrigger(day_of_week="fri", hour=16, minute=10, timezone=PREMARKET_TZ),
        kwargs={"trade_poster": trade_poster, "log_poster": log_post},
        id="weekly_trade_summary",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Fast trailing stop tick — every 30 sec during RTH for 0DTE responsiveness.
    # Lightweight: no indicators, no LLM. Just peak update, scale-out, hard stop.
    # Directional-only (the condor has its own exit monitor), so it follows the
    # same flag — otherwise it wakes twice a minute all session to do nothing.
    if _directional_on:
        scheduler.add_job(
            _trailing_stop_tick_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour="9-15",
                minute="*",
                second="0,30",
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": nc_signal,
                "trade_poster": nc_trade,
                "log_poster": log_post,
            },
            id="trailing_stop_tick",
            replace_existing=True,
            misfire_grace_time=15,
            max_instances=2,  # tolerate a slow tick without blocking the next
            coalesce=True,    # collapse missed firings on restart
        )

    if enable_iron_condor:
        # Condor entry: 10:00 ET Mon-Fri — matches the validated backtest entry
        # time (expected-move + 360-min-to-close strike calc assume 10:00).
        scheduler.add_job(
            _iron_condor_entry_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour=10,
                minute=0,
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": signal_poster,
                "trade_poster": trade_poster,
                "log_poster": log_post,
            },
            id="iron_condor_entry",
            replace_existing=True,
            misfire_grace_time=300,
        )

        # Exit monitor (TIER 2): every 5 min during RTH (10:00-15:55 ET).
        #
        # Cadence history, because it is easy to get wrong twice:
        #   "0,5,...,45"  left a FIFTEEN-MINUTE blind spot every hour (nothing at
        #                 :50/:55) — 26% of the session unwatched. #192 lost its
        #                 whole overshoot inside that hole.
        #   "*/2"         closed the hole but OVERSAMPLED: on #196 it caught a
        #                 2-minute arming window */5 would have missed, turning a
        #                 +$1,204 expiry into -$2,604.
        #   "*/5" + tier-1 (now): no hole, no oversampling. Tier-1 polls spot
        #                 every 15s and escalates HERE on proximity, so the
        #                 danger zone is covered at 15s precision while this cron
        #                 is just the periodic safety net plus the profit-target
        #                 and force-close checks, none of which are time-critical.
        #
        # Frequency stopped being a loss/benefit trade-off once the stop gained its
        # de-bounce (bbd7081) — it is now purely about measurement precision, and
        # tier-1 provides that far more cheaply than a fast chain-fetching cron.
        #
        # Was "0,5,...,45", which left a FIFTEEN-MINUTE BLIND SPOT every hour
        # (nothing at :50 or :55) — 90 minutes of a 345-minute session, 26% of
        # the time with an open 0DTE position and no stop evaluation. Trade #192
        # (2026-10-16) lost its whole overshoot inside that hole: SPY was 768.82
        # at the 11:45 sweep, broke through the 768 short put at 11:55 unwatched,
        # and the 12:00 sweep found the debit at $151 against a $107.50 trigger.
        #
        # Measured on real 1-minute option bars across the 9 stopped trades, the
        # 5-minute cadence paid $6,188 MORE than the debit at the first minute
        # the stop was genuinely true ($3,024 of that on trades that can recur,
        # ~$500 per stop). 2-minute closes most of that gap at ~2.5x the chain
        # fetches rather than 5x for 1-minute.
        scheduler.add_job(
            _iron_condor_exit_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour="10-15",
                minute="*/5",
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": signal_poster,
                "trade_poster": trade_poster,
                "log_poster": log_post,
            },
            id="iron_condor_exit",
            replace_existing=True,
            misfire_grace_time=120,
        )

        # TIER-1 spot poll (opt-in via condor_tier1_seconds). One SPY quote per
        # tick, no option chain; escalates to the tier-2 sweep above only when
        # SPY is near a short strike. max_instances=1 + coalesce so a slow
        # escalation cannot stack: in the danger zone tier-2 runs back-to-back,
        # which is exactly when that is wanted, but never concurrently.
        tier1_s = get_settings().condor_tier1_seconds
        if tier1_s > 0:
            scheduler.add_job(
                _condor_tier1_job,
                CronTrigger(
                    day_of_week="mon-fri",
                    hour="10-15",
                    second=f"*/{tier1_s}",
                    timezone=PREMARKET_TZ,
                ),
                kwargs={
                    "signal_poster": signal_poster,
                    "trade_poster": trade_poster,
                    "log_poster": log_post,
                },
                id="condor_tier1_spot",
                replace_existing=True,
                misfire_grace_time=10,
                max_instances=1,
                coalesce=True,
            )

        # Safety-net force-close at 15:50 ET. The PRIMARY smart force-close now runs
        # in the 15:45 sweep (FORCE_CLOSE_AFTER=15:45) while the position is still
        # whole and quotes are live; this 15:50 re-run catches anything that failed
        # to close (e.g. a leg-shortfall rejection). Both apply the near-strike gate.
        scheduler.add_job(
            _iron_condor_exit_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour=15,
                minute=50,
                timezone=PREMARKET_TZ,
            ),
            kwargs={
                "signal_poster": signal_poster,
                "trade_poster": trade_poster,
                "log_poster": log_post,
                "force": True,
            },
            id="iron_condor_force_close",
            replace_existing=True,
            misfire_grace_time=120,
        )

    # Isolated, alert-only equities scanner — registered only when enabled AND a
    # poster is wired. 15-min RTH, offset from the SPY scan's :00/:15/:30/:45 to
    # avoid simultaneous data-fetch bursts. No execution; no SPY-strategy coupling.
    if get_settings().enable_equities_scanner and stock_signal_poster is not None:
        scheduler.add_job(
            _equities_scan_job,
            CronTrigger(
                day_of_week="mon-fri",
                hour="9-15",
                minute="5,20,35,50",
                timezone=PREMARKET_TZ,
            ),
            kwargs={"stock_signal_poster": nc_stock, "log_poster": log_post},
            id="equities_scan",
            replace_existing=True,
            misfire_grace_time=300,
        )

    # Stock-options engine (self-hosted LLM, own $10k pool). Posts to #stock-signals
    # even in condor-alerts-only mode — it is its own live experiment.
    if get_settings().enable_stock_options and stock_signal_poster is not None:
        scheduler.add_job(
            _stock_options_entry_job,
            CronTrigger(day_of_week="mon-fri", hour="10-15", minute="2,32",
                        timezone=PREMARKET_TZ),
            kwargs={"poster": stock_signal_poster, "log_poster": log_post},
            id="stock_options_entry",
            replace_existing=True,
            misfire_grace_time=300,
            max_instances=1,
        )
        scheduler.add_job(
            _stock_options_exit_job,
            CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*/5",
                        timezone=PREMARKET_TZ),
            kwargs={"poster": stock_signal_poster, "log_poster": log_post},
            id="stock_options_exit",
            replace_existing=True,
            misfire_grace_time=120,
            max_instances=1,
        )
        scheduler.add_job(
            _option_quote_recorder_job,
            CronTrigger(day_of_week="mon-fri", hour="9-15", minute="40,55,10,25",
                        timezone=PREMARKET_TZ),
            id="option_quote_recorder",
            replace_existing=True,
            misfire_grace_time=300,
            max_instances=1,
        )

    log.info("scheduler_built", jobs=[j.id for j in scheduler.get_jobs()])
    return scheduler


# ----------------- WebSocket stream trigger factory -----------------


def make_directional_trigger(
    *,
    main_loop: "asyncio.AbstractEventLoop",
    signal_poster: Poster,
    trade_poster: Poster,
    log_poster: Poster | None = None,
) -> "DirectionalStreamTrigger":
    """Build a DirectionalStreamTrigger wired to the directional scan job.

    The trigger fires when Alpaca's real-time stream detects a volume surge
    or news drop on a watchlist ticker, then immediately calls the full
    directional scan (same logic as the 30-min fallback, but demand-driven).
    """
    from integrations.alpaca_stream import DirectionalStreamTrigger

    log_post = log_poster or _noop_poster
    watchlist = load_tickers()

    async def on_trigger(ticker: str, reason: str) -> None:
        log.info("stream_triggered_scan", ticker=ticker, reason=reason)
        await _directional_scan_job(
            signal_poster=signal_poster,
            trade_poster=trade_poster,
            log_poster=log_post,
        )

    return DirectionalStreamTrigger(
        main_loop=main_loop,
        on_trigger=on_trigger,
        watchlist=watchlist,
    )


# ----------------- manual runners (for `--once` and tests) -----------------


async def run_premarket_once(
    research_poster: Poster, *, log_poster: Poster | None = None
) -> None:
    """Trigger the pre-market job immediately."""
    await _premarket_job(
        research_poster=research_poster, log_poster=log_poster or _noop_poster
    )


async def run_intraday_once(
    signal_poster: Poster,
    *,
    log_poster: Poster | None = None,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Trigger the intraday-scan job immediately."""
    await _intraday_scan_job(
        signal_poster=signal_poster,
        log_poster=log_poster or _noop_poster,
        clock_fetcher=clock_fetcher,
    )


async def run_directional_once(
    signal_poster: Poster,
    trade_poster: Poster,
    *,
    log_poster: Poster | None = None,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Trigger the directional-intraday scan + execute immediately."""
    await _directional_scan_job(
        signal_poster=signal_poster,
        trade_poster=trade_poster,
        log_poster=log_poster or _noop_poster,
        clock_fetcher=clock_fetcher,
    )


async def run_directional_exit_once(
    signal_poster: Poster,
    *,
    log_poster: Poster | None = None,
    force: bool = False,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Trigger the directional exit monitor immediately."""
    await _directional_exit_job(
        signal_poster=signal_poster,
        log_poster=log_poster or _noop_poster,
        force=force,
        clock_fetcher=clock_fetcher,
    )


async def run_iron_condor_once(
    signal_poster: Poster,
    trade_poster: Poster,
    *,
    log_poster: Poster | None = None,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Trigger the iron-condor entry job immediately."""
    await _iron_condor_entry_job(
        signal_poster=signal_poster,
        trade_poster=trade_poster,
        log_poster=log_poster or _noop_poster,
        clock_fetcher=clock_fetcher,
    )


async def run_exit_monitor_once(
    signal_poster: Poster,
    trade_poster: Poster,
    *,
    log_poster: Poster | None = None,
    force: bool = False,
    clock_fetcher: ClockFetcher = alpaca_client.get_market_clock,
) -> None:
    """Trigger the exit-monitor job immediately."""
    await _iron_condor_exit_job(
        signal_poster=signal_poster,
        trade_poster=trade_poster,
        log_poster=log_poster or _noop_poster,
        clock_fetcher=clock_fetcher,
        force=force,
    )
