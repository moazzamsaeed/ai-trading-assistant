"""Shadow-track condor SKIPPED days — what would the trade have done?

Every entry filter (prior-day ADX, VIX1D, event blackout) is a claim that the
skipped day was worse than a normal one. This checks that claim going forward,
one real day at a time, so the filters are judged on evidence instead of on the
odd forced trade. Run post-close by a systemd timer (16:30 ET Mon-Fri), it
classifies the session:

  traded       a normal condor opened → nothing to shadow
  forced       a filter said HOLD but the user forced a trade (forced_override)
               → record the ACTUAL P&L next to the shadow (an ongoing check of
               the replay itself)
  adx / vix    engine HOLD → shadow the condor it would have sold
  event        blackout day (the engine never ran) → shadow
  other        engine HOLD for any other reason (inputs missing, build failed…)
  no_decision  not a blackout yet no decision recorded — daemon down? → shadow
               and say so

Strikes come from the HOLD row's own spot + VIX1D, through the engine's EM
formula, so they are the strikes live would have sold. Days with no engine row
fall back to the replay's straddle-derived strikes. Pricing and exits are
backtest_condor_filter_review.simulate() on real 15-min option bars under the
CURRENT profit-target setting. That replay runs ~$125/trade optimistic vs live
fills (validated 2026-12-01), so read the tally relatively: are skipped days
worse than traded ones?

One JSON line per session in data/shadow_skipped.jsonl (idempotent by date).

Usage: python -m scripts.shadow_skipped_days [--post] [--date YYYY-MM-DD]
                                             [--backfill-from YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

LOG = Path("data/shadow_skipped.jsonl")
DB = "data/trademaster.db"
FILTERS = ("adx", "vix", "event", "other", "no_decision")
LOOKBACK_DAYS = 7


def _decision_rows(d: date) -> list[tuple]:
    """Condor engine decisions for `d`: (created_at, action, reasoning, payload)."""
    c = sqlite3.connect(DB)
    return c.execute(
        "select created_at, action, reasoning, payload from signals "
        "where substr(created_at,1,10)=? and (reasoning like 'vrp_condor_v2%' "
        "or reasoning like '[FORCED%') order by id", (str(d),)).fetchall()


def _condor_trade(d: date) -> tuple | None:
    c = sqlite3.connect(DB)
    return c.execute(
        "select id, realized_pnl_usd, extra from trades where strategy='spy_0dte_ic' "
        "and substr(opened_at,1,10)=? order by id limit 1", (str(d),)).fetchone()


def _hold_filter(reason: str) -> str:
    if "trending" in reason:
        return "adx"
    if "vol too rich" in reason:
        return "vix"
    return "other"


def classify(d: date, is_blackout) -> dict:
    """→ {kind, filter, hold_row, trade}. Pure over the DB + the blackout lookup."""
    rows = _decision_rows(d)
    holds = [r for r in rows if r[1] == "hold"]
    trade = _condor_trade(d)
    if trade is not None:
        extra = json.loads(trade[2] or "{}")
        if extra.get("forced_override"):
            filt = _hold_filter(holds[0][2]) if holds else "adx"
            return {"kind": "forced", "filter": filt, "hold": holds[0] if holds else None,
                    "trade": trade}
        return {"kind": "traded", "filter": None, "hold": None, "trade": trade}
    if holds:
        return {"kind": "skipped", "filter": _hold_filter(holds[-1][2]),
                "hold": holds[-1], "trade": None}
    if is_blackout(d):
        return {"kind": "skipped", "filter": "event", "hold": None, "trade": None}
    return {"kind": "skipped", "filter": "no_decision", "hold": None, "trade": None}


def engine_strikes(hold_row) -> list[float] | None:
    """The strikes live would have sold, from the HOLD row's recorded spot + VIX1D."""
    from agents.options.condor_engine import K_SHORT, WING, YEAR_MIN
    from trademaster.timeutils import to_et

    if hold_row is None:
        return None
    p = json.loads(hold_row[3] or "{}")
    try:
        spot = float(p["spy_mid"])
        vix = float(p["vix1d"])
    except (KeyError, TypeError, ValueError):
        return None
    now_et = to_et(datetime.fromisoformat(hold_row[0]).replace(tzinfo=UTC))
    close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    mtc = max((close - now_et).total_seconds() / 60.0, 1.0)
    em = spot * (vix / 100.0) * math.sqrt(mtc / YEAR_MIN)
    sp = round(spot - K_SHORT * em)
    sc = round(spot + K_SHORT * em)
    return [sp - WING, sp, sc, sc + WING]


def _load_log() -> dict[str, dict]:
    if not LOG.exists():
        return {}
    return {r["d"]: r for r in map(json.loads, LOG.read_text().splitlines()) if r}


def _save_log(recs: dict[str, dict]) -> None:
    LOG.write_text("".join(json.dumps(recs[k]) + "\n" for k in sorted(recs)))


def shadow_day(d: date, path, fr, target_usd: float) -> dict | None:
    """Record for one session, or None when there is nothing to shadow."""
    from trademaster.event_calendar import is_blackout_day

    if d not in path or "09:45" not in path[d] or "15:45" not in path[d]:
        return None                                   # not a session / bars not in yet
    cls = classify(d, fr.event_for if d.year < 2026 else is_blackout_day)
    if cls["kind"] == "traded":
        return None
    strikes = engine_strikes(cls["hold"])
    source = "engine" if strikes else "replay"
    if cls["kind"] == "forced":
        extra = json.loads(cls["trade"][2] or "{}")
        try:
            sp = float(extra["short_put"][-8:]) / 1000
            sc = float(extra["short_call"][-8:]) / 1000
            w = float(extra.get("wing_width", 5))
            strikes = [sp - w, sp, sc, sc + w]
            source = "actual"
        except (KeyError, TypeError, ValueError):
            pass
    rec = fr.fetch_day(d, path[d]["09:45"], False, strikes=strikes)
    out = {"d": str(d), "kind": cls["kind"], "filter": cls["filter"], "strikes_from": source,
           "target_usd": target_usd}
    if cls["hold"] is not None:
        p = json.loads(cls["hold"][3] or "{}")
        out.update({"vix1d": p.get("vix1d"), "prior_adx": p.get("prior_adx")})
    if cls["kind"] == "forced":
        out.update({"trade_id": cls["trade"][0], "actual": cls["trade"][1]})
    if not rec or "skip" in rec:
        out["status"] = "unpriced"
        return out
    out["strikes"] = rec["strikes"]
    for slip in (0.04, 0.08):
        r = fr.simulate(rec, path[d], target_usd, slip)
        out[f"shadow_{slip}"] = None if r is None else round(r[0])
        if slip == 0.04:
            out["exit"] = None if r is None else r[1]
    out["status"] = "priced" if out["shadow_0.04"] is not None else "unpriced"
    return out


def _fmt(x) -> str:
    return "n/a" if x is None else f"${x:+,.0f}"


def day_message(r: dict) -> str:
    label = {"adx": "trend filter (ADX)", "vix": "volatility filter (VIX1D)",
             "event": "event blackout", "other": "engine HOLD (other)",
             "no_decision": "NO DECISION RECORDED — was the daemon running?"}[r["filter"]]
    lp, sp, sc, lc = r.get("strikes") or [None] * 4
    head = f"👻 **Condor shadow — {r['d']}** · "
    head += (f"skipped by **{label}**" if r["kind"] == "skipped"
             else f"**forced** past the {label} (trade #{r['trade_id']})")
    if r["status"] != "priced":
        return head + "\nCould not price it from option bars — no shadow result today."
    body = (f"\nWould have sold {sp:.0f}/{sc:.0f} (wings {lp:.0f}/{lc:.0f}) · "
            f"shadow result **{_fmt(r['shadow_0.04'])}** "
            f"({_fmt(r['shadow_0.08'])} at worse fills) · exit: {r['exit']}")
    if r["kind"] == "forced":
        body += f"\nActual result: **{_fmt(r['actual'])}** (replay vs real fill check)"
    return head + body


def tally_message(recs: dict[str, dict]) -> str:
    lines = ["**Running tally of skipped days** (shadow result per day, normal / worse fills):"]
    for f in FILTERS:
        xs = [r for r in recs.values() if r["filter"] == f and r["status"] == "priced"]
        if not xs:
            continue
        a = [r["shadow_0.04"] for r in xs]
        b = [r["shadow_0.08"] for r in xs]
        wins = sum(1 for x in a if x > 0)
        lines.append(f"• {f}: {len(xs)} days · {wins} would-have-won · total {_fmt(sum(a))} / "
                     f"{_fmt(sum(b))} · avg {_fmt(sum(a) / len(a))}")
    forced = [r for r in recs.values()
              if r["kind"] == "forced" and r.get("actual") is not None
              and r["status"] == "priced"]
    if forced:
        actual = sum(r["actual"] for r in forced)
        shadowed = sum(r["shadow_0.04"] for r in forced)
        lines.append(f"• forced trades: {len(forced)} · actual {_fmt(actual)} "
                     f"vs shadow {_fmt(shadowed)}")
    lines.append("_Shadow runs ~$125/trade rosier than real fills — compare categories, "
                 "not the dollar level. Traded days averaged ≈ +$179 in the same replay._")
    return "\n".join(lines)


async def _post(text: str) -> None:
    import aiohttp

    from trademaster.config import get_settings
    s = get_settings()
    token = s.discord_bot_token.get_secret_value()
    cid = s.discord_channel_logs
    if not token or not cid:
        print("(no discord token/channel — skipping post)")
        return
    url = f"https://discord.com/api/v10/channels/{cid}/messages"
    async with aiohttp.ClientSession(headers={"Authorization": f"Bot {token}"}) as sess:
        await sess.post(url, json={"content": text[:1900]})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--post", action="store_true")
    ap.add_argument("--date")
    ap.add_argument("--backfill-from")
    args = ap.parse_args()
    # backtest_strangle (imported via the filter review) parses sys.argv[1] as a
    # float at import time — hand it a clean argv.
    sys.argv = sys.argv[:1]
    from scripts import backtest_condor_filter_review as fr
    from trademaster.config import get_settings
    from trademaster.timeutils import today_et

    fr.CACHE.mkdir(parents=True, exist_ok=True)
    end = date.fromisoformat(args.date) if args.date else today_et()
    # The daily run looks back a week so sessions missed while the machine was off
    # (2026-11-20..25) still get recorded the next time it runs.
    start = (date.fromisoformat(args.backfill_from) if args.backfill_from
             else end - timedelta(days=LOOKBACK_DAYS))
    path, _ = fr.load_spy(start)
    target = float(get_settings().condor_profit_target_usd)
    recs = _load_log()
    new = []
    d = start
    while d <= end:
        # Re-shadow a day already on file only when explicitly asked for it.
        if str(d) not in recs or args.backfill_from or args.date:
            r = shadow_day(d, path, fr, target)
            if r is not None:
                recs[r["d"]] = r
                new.append(r)
        d += timedelta(days=1)
    _save_log(recs)
    for r in new:
        print(day_message(r))
    if new:
        print(tally_message(recs))
    else:
        print(f"{end}: nothing new to shadow (condor traded, or no session)")
    # Backfills print only; the daily run posts each newly recorded day + the tally.
    if args.post and new and not args.backfill_from:
        asyncio.run(_post("\n".join(day_message(r) for r in new) + "\n\n" + tally_message(recs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
