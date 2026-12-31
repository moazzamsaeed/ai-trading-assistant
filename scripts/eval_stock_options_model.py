"""PHASE 1 — how good is the untrained model on history it cannot recognise?

  run    ask the self-hosted model for an entry decision on N anonymized historical
         snapshots (dataset v2). Resumable. Pauses itself during market hours so
         the live engine keeps the Spark.
  score  replay every BUY's own plan on real 1-minute option prices
         (agents/stock_options/sim.py) and compare against baselines scored on the
         SAME moments:
           never trade · always call · always put (|Δ|≈0.45, 7–21 DTE, −40%/+60%,
           out 2 days before expiry) · the model's direction with that fixed
           contract and plan (does its contract/exit choice add anything?)

The TEST split is sealed: `--split test` is refused without --final.

Usage:
  .venv/bin/python -m scripts.eval_stock_options_model run   [--split tune] [--n 600]
  .venv/bin/python -m scripts.eval_stock_options_model score [--split tune]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time as _time
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import integrations.alpaca_client as ac
from agents.stock_options import brain, research
from agents.stock_options.sim import SimResult, simulate_plan
from scripts.build_stock_options_dataset import CACHE, Ctx, opt_bars
from scripts.build_stock_options_dataset_v2 import HORIZON, OUT
from trademaster.config import get_settings
from trademaster.llm import local_client
from trademaster.timeutils import ET, to_et

POOL = 10_000.0
ACCOUNT = {"pool_value_usd": POOL, "available_cash_usd": POOL, "realized_today_usd": 0.0,
           "open_positions": [], "last_10_closed": []}
PAUSE = (time(9, 20), time(16, 20))     # ET weekdays: the live engine owns the Spark


def _samples(split: str) -> list[dict]:
    p = OUT / f"samples_{split}.jsonl"
    return [json.loads(x) for x in p.open()]


def _select(samples: list[dict], n: int, seed: int = 7) -> list[dict]:
    """Round-robin across tickers after a seeded shuffle: every stock and every
    part of the period is represented."""
    usable = [s for s in samples if s["raw"].get("option_menu")]
    by = defaultdict(list)
    for s in usable:
        by[s["ticker"]].append(s)
    rng = random.Random(seed)
    for v in by.values():
        rng.shuffle(v)
    out, i = [], 0
    while len(out) < n and any(i < len(v) for v in by.values()):
        for tk in sorted(by):
            if i < len(by[tk]) and len(out) < n:
                out.append(by[tk][i])
        i += 1
    return out


def prompt_for(sample: dict) -> tuple[str, dict, dict, float]:
    anon, acct, scale = research.anonymize(sample["raw"], ACCOUNT)
    return brain.entry_prompt(anon, sample["market"], acct), anon, acct, scale


def _paused(now: datetime) -> bool:
    et = to_et(now)
    return et.weekday() < 5 and PAUSE[0] <= et.time() < PAUSE[1]


# ----------------------------------------------------------------- run

async def run(split: str, n: int, out: Path) -> None:
    if not local_client.is_configured():
        raise SystemExit("LOCAL_LLM_BASE_URL / LOCAL_LLM_MODEL not set")
    picked = _select(_samples(split), n)
    done = {json.loads(x)["id"] for x in out.open()} if out.exists() else set()
    todo = [s for s in picked if s["id"] not in done]
    print(f"{len(picked)} selected, {len(done)} done, {len(todo)} to go "
          f"(effort={get_settings().local_llm_reasoning_effort})", flush=True)
    sem = asyncio.Semaphore(get_settings().local_llm_parallel)
    lock = asyncio.Lock()
    t0 = _time.time()
    count = 0

    async def one(s: dict) -> None:
        nonlocal count
        async with sem:
            while _paused(datetime.now(UTC)):
                await asyncio.sleep(300)
            prompt, *_ = prompt_for(s)
            started = _time.time()
            try:
                resp, reasoning = await local_client.complete_with_reasoning(
                    prompt, system=brain.ENTRY_SYSTEM)
                rec = {"id": s["id"], "reply": resp.text, "reasoning": reasoning,
                       "out_tokens": resp.output_tokens, "in_tokens": resp.input_tokens}
            except Exception as e:  # noqa: BLE001 — record it, retry on the next run
                print(f"  {s['id']}: {type(e).__name__}: {e}", flush=True)
                return
            rec["secs"] = round(_time.time() - started, 1)
            async with lock:
                with out.open("a") as f:
                    f.write(json.dumps(rec) + "\n")
                count += 1
                if count % 10 == 0:
                    rate = (_time.time() - t0) / count
                    print(f"  {count}/{len(todo)}  {rate:.0f}s each, "
                          f"~{rate * (len(todo) - count) / 3600:.1f}h left", flush=True)

    await asyncio.gather(*(one(s) for s in todo))
    print(f"done: {count} new decisions → {out}", flush=True)


# ----------------------------------------------------------------- score

class Scorer:
    def __init__(self, samples: list[dict]):
        self.sessions = {date.fromisoformat(k): time.fromisoformat(v) for k, v in
                         json.loads((OUT / "sessions.json").read_text()).items()}
        self.table = research.spread_table()
        self._ctx: dict[str, Ctx] = {}
        days = [date.fromisoformat(s["day"]) for s in samples]
        self.lo, self.hi = min(days), max(days)

    def ctx(self, tk: str, split: str) -> Ctx:
        if tk not in self._ctx:
            lo, hi = research.SPLITS[split]
            hi = min(hi, to_et(datetime.now(UTC)).date() - timedelta(days=1))
            self._ctx[tk] = Ctx(tk, lo, hi + HORIZON)
        return self._ctx[tk]

    def option_path(self, occ: str, t0: datetime, expiry: date):
        key = CACHE / "v2paths" / f"{occ}_{t0:%Y%m%d%H%M}.json"
        if key.exists():
            rows = json.loads(key.read_text())
        else:
            end = datetime.combine(expiry, self.sessions.get(expiry, time(16)), ET)
            end = min(end.astimezone(UTC), datetime.now(UTC) - timedelta(minutes=20))
            rows = opt_bars([occ], t0, end).get(occ, [])
            key.parent.mkdir(parents=True, exist_ok=True)
            key.write_text(json.dumps(rows))
        return [(datetime.fromisoformat(ts) + timedelta(minutes=1), px) for ts, px, _v in rows]

    def stock_path(self, s: dict, split: str):
        c = self.ctx(s["ticker"], split)
        f = s.get("split_factor", 1.0)
        t0 = self.t0(s)
        return [(b.timestamp + timedelta(minutes=5), float(b.close) * f)
                for b in c.m5 if b.timestamp + timedelta(minutes=5) > t0 - timedelta(minutes=5)]

    @staticmethod
    def t0(s: dict) -> datetime:
        return datetime.combine(date.fromisoformat(s["day"]),
                                time.fromisoformat(s["time"]), ET).astimezone(UTC)

    def simulate(self, s: dict, split: str, c: dict) -> SimResult:
        day = date.fromisoformat(s["day"])
        spread = research.spread_for(self.table, s["ticker"], (c["expiry"] - day).days)
        return simulate_plan(
            right=c["right"], strike=c["strike"], expiry=c["expiry"], t0=self.t0(s),
            limit=c["limit"], mid0=c["mid"], spread=spread, plan=c["plan"],
            opt_path=self.option_path(c["occ"], self.t0(s), c["expiry"]),
            stock_path=self.stock_path(s, split), sessions=self.sessions)

    def fixed(self, s: dict, right: str) -> dict | None:
        """The baseline contract: nearest expiry 7–21 DTE, |Δ| closest to 0.45."""
        day = date.fromisoformat(s["day"])
        menu = s["raw"]["option_menu"]
        exps = [e for e in menu if 7 <= e["dte"] <= 21] or [e for e in menu if e["dte"] >= 7]
        if not exps:
            return None
        e = exps[0]
        rows = [r for r in e.get(f"{right}s", []) if r[4] is not None and r[2]]
        if not rows:
            return None
        r = min(rows, key=lambda r: abs(abs(r[4]) - 0.45))
        exp = date.fromisoformat(e["expiry"])
        later = sorted(d for d in self.sessions if d <= exp - timedelta(days=2) and d > day)
        out_day = later[-1] if later else exp
        return {"occ": ac.build_occ_symbol(s["ticker"], exp, right, r[0]), "right": right,
                "expiry": exp, "strike": float(r[0]), "mid": (r[1] + r[2]) / 2, "limit": r[2],
                "plan": {"stop": {"type": "option_pct", "value": -40.0},
                         "take_profit": {"type": "option_pct", "value": 60.0},
                         "time_exit": f"{out_day} 10:00", "review_minutes": 390}}


def _stats(xs: list[float]) -> str:
    if not xs:
        return "n=0"
    m = statistics.mean(xs)
    rng = random.Random(1)
    boots = sorted(statistics.mean(rng.choices(xs, k=len(xs))) for _ in range(2000))
    lo, hi = boots[50], boots[1949]
    return (f"n={len(xs):4d}  win {sum(x > 0 for x in xs) / len(xs):4.0%}  mean {m:+7.1%} "
            f"[95% {lo:+.1%}…{hi:+.1%}]  median {statistics.median(xs):+7.1%}")


def score(split: str, responses: Path, out: Path) -> None:
    by_id = {s["id"]: s for s in _samples(split)}
    resp = [json.loads(x) for x in responses.open()]
    sc = Scorer([by_id[r["id"]] for r in resp if r["id"] in by_id])
    rows = []
    for i, r in enumerate(resp, 1):
        s = by_id.get(r["id"])
        if s is None:
            continue
        _prompt, anon, acct, scale = prompt_for(s)
        d = brain.parse_entry(r["reply"], menu=anon["option_menu"],
                              cash=acct["available_cash_usd"], ticker="STOCK")
        row = {"id": s["id"], "ticker": s["ticker"], "time": s["time"], "action": d.action,
               "rejected": d.rejected, "confidence": d.confidence, "secs": r.get("secs")}
        if d.action == "BUY" and not d.rejected:
            c = research.map_back(d, raw_menu=s["raw"]["option_menu"],
                                  anon_menu=anon["option_menu"], scale=scale,
                                  ticker=s["ticker"])
            if c:
                res = sc.simulate(s, split, c)
                dte = (c["expiry"] - date.fromisoformat(s["day"])).days
                row.update(right=c["right"], dte=dte, qty=c["qty"], plan=c["plan"],
                           filled=res.filled, valid=res.valid, exit=res.exit,
                           pnl_pct=res.pnl_pct, fill=res.fill,
                           pnl_usd=(res.pnl_pct * res.fill * 100 * c["qty"]) if res.filled
                           else 0.0)
        for right in ("call", "put"):
            c = sc.fixed(s, right)
            if c:
                res = sc.simulate(s, split, c)
                row[f"base_{right}"] = res.pnl_pct if (res.filled and res.valid) else None
        rows.append(row)
        if i % 50 == 0:
            print(f"  scored {i}/{len(resp)}", flush=True)
    with out.open("w") as f:
        for row in rows:
            f.write(json.dumps(row, default=str) + "\n")
    report(rows)


def report(rows: list[dict]) -> None:
    n = len(rows)
    buys = [r for r in rows if r["action"] == "BUY" and not r["rejected"]]
    traded = [r for r in buys if r.get("filled") and r.get("valid")]
    print(f"\n{n} decisions: BUY {len(buys)} ({len(buys) / max(n, 1):.0%}), "
          f"NO_TRADE {sum(r['action'] == 'NO_TRADE' for r in rows)}, "
          f"rejected {sum(bool(r['rejected']) for r in rows)}, "
          f"BUY unfilled {sum(1 for r in buys if r.get('filled') is False)}, "
          f"invalid data {sum(1 for r in buys if r.get('filled') and not r.get('valid'))}")
    print("\nPer trade, return on premium (after spread):")
    print("  MODEL           ", _stats([r["pnl_pct"] for r in traded]))
    calls = [r["base_call"] for r in rows if r.get("base_call") is not None]
    puts = [r["base_put"] for r in rows if r.get("base_put") is not None]
    print("  ALWAYS CALL     ", _stats(calls))
    print("  ALWAYS PUT      ", _stats(puts))
    same = [r[f"base_{r['right']}"] for r in traded if r.get(f"base_{r['right']}") is not None]
    print("  model direction, fixed contract+plan", _stats(same))
    usd = sum(r["pnl_usd"] for r in traded)
    print(f"\nModel P&L at its own sizes: ${usd:+,.0f} over {len(traded)} trades "
          f"(each decision seen alone on a fresh ${POOL:,.0f} pool)")
    for key, label in (("right", "direction"), ("dte_b", "days to expiry"), ("ticker", "stock"),
                       ("time", "decision time"), ("exit_k", "exit")):
        g = defaultdict(list)
        for r in traded:
            if key == "dte_b":
                k = research.dte_bucket(r["dte"])
            elif key == "exit_k":
                k = " ".join((r["exit"] or "").replace(":", "").split()[:2])
            else:
                k = r[key]
            g[k].append(r["pnl_pct"])
        print(f"\nBy {label}:")
        for k, v in sorted(g.items(), key=lambda kv: str(kv[0])):
            print(f"  {k!s:16} {_stats(v)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "score"])
    ap.add_argument("--split", default="tune", choices=list(research.SPLITS))
    ap.add_argument("--n", type=int, default=600)
    ap.add_argument("--final", action="store_true", help="unseal the test split (once)")
    a = ap.parse_args()
    if a.split == "test" and not a.final:
        raise SystemExit("the test split is sealed; it is for the one final run (--final)")
    model = get_settings().local_llm_model or "model"
    tag = f"{model}_{get_settings().local_llm_reasoning_effort or 'default'}_{a.split}"
    responses = OUT / f"eval_{tag}.jsonl"
    if a.cmd == "run":
        asyncio.run(run(a.split, a.n, responses))
    else:
        score(a.split, responses, OUT / f"scored_{tag}.jsonl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
