"""The statistical baseline the LLM has to beat.

Same moments, same snapshot, no language model: ~40 numbers from the snapshot
(price action, structure, indicators, implied vol, market tape, time of day) →
two ridge regressions trained on the TRAIN period only, predicting the return of
the standard call and the standard put (|Δ|≈0.45, 7–21 DTE, −40%/+60%, out 2
days before expiry — the same fixed trades the eval scores as baselines).

Policy: buy the side with the higher predicted return if it is > 0, else skip.
Scored on the tune period, overall and on the exact moments the LLM was asked.

  labels  simulate the standard call and put for every moment of a split
          (cached, resumable; real 1-min option prices)
  fit     train on train, report on tune

Usage:
  .venv/bin/python -m scripts.stock_options_stat_baseline labels --split train
  .venv/bin/python -m scripts.stock_options_stat_baseline labels --split tune
  .venv/bin/python -m scripts.stock_options_stat_baseline fit
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import time

import numpy as np

from scripts.build_stock_options_dataset_v2 import OUT
from scripts.eval_stock_options_model import Scorer, _samples, _stats

CLIP = 1.5            # cap a label at +150% so one 10-bagger doesn't drive the fit
ALPHAS = (1.0, 10.0, 100.0, 1000.0)


# ----------------------------------------------------------------- labels

def labels(split: str, workers: int) -> None:
    out = OUT / f"labels_{split}.jsonl"
    done = {json.loads(x)["id"] for x in out.open()} if out.exists() else set()
    samples = [s for s in _samples(split) if s["id"] not in done and s["raw"].get("option_menu")]
    sc = Scorer(samples or _samples(split))
    for tk in sorted({s["ticker"] for s in samples}):
        sc.ctx(tk, split)            # build per-ticker data once, before the threads
    lock = threading.Lock()
    print(f"{len(samples)} moments to label ({len(done)} done)", flush=True)

    def one(s):
        row = {"id": s["id"]}
        for right in ("call", "put"):
            c = sc.fixed(s, right)
            if c is None:
                row[right] = None
                continue
            try:
                r = sc.simulate(s, split, c)
                row[right] = r.pnl_pct if (r.filled and r.valid) else None
            except Exception as e:  # noqa: BLE001
                print(f"  {s['id']} {right}: {type(e).__name__}: {e}", flush=True)
                return None
        return row

    n = 0
    with out.open("a") as f, ThreadPoolExecutor(workers) as ex:
        for row in ex.map(one, samples):
            if row:
                with lock:
                    f.write(json.dumps(row) + "\n")
                n += 1
                if n % 500 == 0:
                    f.flush()
                    print(f"  {n}/{len(samples)}", flush=True)
    print(f"labelled {n} → {out}", flush=True)


# ----------------------------------------------------------------- features

def _f(x) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError):
        return 0.0


def features(s: dict) -> dict[str, float]:
    r = s["raw"]
    px = _f(r["price"]) or 1.0
    pa = r.get("price_action") or {}
    lv = pa.get("levels") or {}
    st = pa.get("structure_last_hour") or {}
    rs = pa.get("relative_strength") or {}
    i5 = r.get("intraday_5m") or {}
    d = r.get("daily") or {}
    m = s.get("market") or {}
    atr_d = _f(d.get("atr14_daily")) or px * 0.02
    menu = r.get("option_menu") or []
    near = next((e for e in menu if 7 <= e.get("dte", 0) <= 21), menu[0] if menu else {})
    first = menu[0] if menu else {}
    res = (lv.get("resistance") or [{}])[0]
    sup = (lv.get("support") or [{}])[0]
    prev = lv.get("prev_day") or {}
    or30 = lv.get("opening_range_30m") or [px, px]
    t = time.fromisoformat(s["time"])

    def rel(v):     # price level → distance from price in daily ATRs
        return (_f(v) - px) / atr_d if v is not None else 0.0

    return {
        "day_change_pct": _f(r.get("day_change_pct")),
        "gap_pct": _f(lv.get("gap_pct")),
        "pos_in_day_range": _f(lv.get("pos_in_day_range_pct")) / 100,
        "pct_from_52w_high": _f(lv.get("pct_from_52w_high")),
        "atr_to_20d_high": rel(lv.get("high_20d")),
        "atr_to_20d_low": rel(lv.get("low_20d")),
        "atr_to_prev_high": rel(prev.get("high")),
        "atr_to_prev_low": rel(prev.get("low")),
        "atr_to_or30_high": rel(or30[1]),
        "atr_to_or30_low": rel(or30[0]),
        "atr_to_open": rel(lv.get("today_open")),
        "res_dist_atr": _f(res.get("dist_atr")) if res else 0.0,
        "res_touches": _f(res.get("touches")),
        "sup_dist_atr": _f(sup.get("dist_atr")) if sup else 0.0,
        "sup_touches": _f(sup.get("touches")),
        "hh_minus_ll": _f(st.get("higher_highs")) - _f(st.get("lower_lows")),
        "rs_today": _f(rs.get("vs_spy_today_pct")),
        "rs_5d": _f(rs.get("vs_spy_5d_pct")),
        "rs_20d": _f(rs.get("vs_spy_20d_pct")),
        "pct_from_vwap": _f(i5.get("pct_from_vwap")),
        "rsi9": _f(i5.get("rsi9")),
        "ema20_vs_50": (_f(i5.get("ema20")) - _f(i5.get("ema50"))) / atr_d,
        "macd_hist_atr": (_f(i5.get("macd")) - _f(i5.get("macd_signal"))) / atr_d,
        "atr10_5m_pct": _f(i5.get("atr10")) / px * 100,
        "volume_ratio": _f(i5.get("volume_ratio_20")),
        "sma20_dist": (px - _f(d.get("sma20"))) / atr_d if d.get("sma20") else 0.0,
        "sma50_dist": (px - _f(d.get("sma50"))) / atr_d if d.get("sma50") else 0.0,
        "sma200_dist": (px - _f(d.get("sma200"))) / atr_d if d.get("sma200") else 0.0,
        "ret_5d": _f(d.get("ret_5d_pct")),
        "ret_20d": _f(d.get("ret_20d_pct")),
        "adx_daily": _f(d.get("adx14_daily")),
        "rsi_daily": _f(d.get("rsi14_daily")),
        "atr_daily_pct": atr_d / px * 100,
        "iv_near": _f(near.get("atm_iv_pct")),
        "iv_front": _f(first.get("atm_iv_pct")),
        "iv_vs_realized": _f(near.get("atm_iv_pct"))
        / max(atr_d / px * 100 * math.sqrt(252) / 1.25, 1),
        "spy_day": _f(m.get("SPY_day_change_pct")),
        "spy_5d": _f(m.get("SPY_5d_change_pct")),
        "qqq_day": _f(m.get("QQQ_day_change_pct")),
        "qqq_20d": _f(m.get("QQQ_20d_change_pct")),
        "minutes_to_close": _f(r.get("minutes_to_close")) / 390,
        "t_morning": float(t.hour < 11),
        "t_afternoon": float(t.hour >= 14),
    }


# ----------------------------------------------------------------- fit

def _load(split: str):
    lab = {}
    p = OUT / f"labels_{split}.jsonl"
    for x in p.open():
        r = json.loads(x)
        lab[r["id"]] = r
    rows = []
    for s in _samples(split):
        r = lab.get(s["id"])
        if r and r.get("call") is not None and r.get("put") is not None:
            rows.append((s, features(s), r["call"], r["put"]))
    names = list(rows[0][1])
    x = np.array([[f[n] for n in names] for _s, f, _c, _p in rows])
    yc = np.array([c for *_, c, _p in rows])
    yp = np.array([p for *_, p in rows])
    return rows, names, x, yc, yp


def _ridge(x, y, alpha):
    xa = np.hstack([x, np.ones((len(x), 1))])
    reg = alpha * np.eye(xa.shape[1])
    reg[-1, -1] = 0
    return np.linalg.solve(xa.T @ xa + reg, xa.T @ y)


def _pred(x, w):
    return np.hstack([x, np.ones((len(x), 1))]) @ w


def _policy(pc, pp, yc, yp, edge=0.0):
    """→ list of realised returns for the trades taken, and the trade sides."""
    out, sides = [], []
    for a, b, c, p in zip(pc, pp, yc, yp, strict=True):
        if max(a, b) <= edge:
            sides.append(None)
            continue
        if a >= b:
            out.append(c)
            sides.append("call")
        else:
            out.append(p)
            sides.append("put")
    return out, sides


def fit() -> None:
    rows_tr, names, xtr, yc_tr, yp_tr = _load("train")
    rows_te, _n, xte, yc_te, yp_te = _load("tune")
    mu, sd = xtr.mean(0), xtr.std(0) + 1e-9
    ztr, zte = (xtr - mu) / sd, (xte - mu) / sd
    yc_c, yp_c = np.clip(yc_tr, -1, CLIP), np.clip(yp_tr, -1, CLIP)
    print(f"train {len(rows_tr)} moments, tune {len(rows_te)}; {len(names)} features")

    # choose the ridge strength by walk-forward inside TRAIN (first 70% → last 30%)
    cut = int(len(ztr) * 0.7)
    order = np.argsort([s["day"] + s["time"] for s, *_ in rows_tr])
    a_idx, b_idx = order[:cut], order[cut:]
    best = None
    for alpha in ALPHAS:
        wc = _ridge(ztr[a_idx], yc_c[a_idx], alpha)
        wp = _ridge(ztr[a_idx], yp_c[a_idx], alpha)
        got, _ = _policy(_pred(ztr[b_idx], wc), _pred(ztr[b_idx], wp),
                         yc_tr[b_idx], yp_tr[b_idx])
        m = statistics.mean(got) if got else -9
        print(f"  alpha {alpha:>6}: inner-validation {len(got)} trades, mean {m:+.1%}")
        if best is None or m > best[1]:
            best = (alpha, m)
    alpha = best[0]
    wc, wp = _ridge(ztr, yc_c, alpha), _ridge(ztr, yp_c, alpha)
    pc, pp = _pred(zte, wc), _pred(zte, wp)

    def report(label, idx):
        got, sides = _policy(pc[idx], pp[idx], yc_te[idx], yp_te[idx])
        hit = sum(1 for i, sd_ in zip(idx, sides, strict=True) if sd_ and
                  ((yc_te[i] > yp_te[i]) == (sd_ == "call")))
        print(f"\n{label}: {len(idx)} moments, trades {len(got)} ({len(got) / len(idx):.0%})")
        print("  STAT MODEL    ", _stats(got))
        print(f"  right side    {hit}/{len(got)}")
        print("  ALWAYS CALL   ", _stats(list(yc_te[idx])))
        print("  ALWAYS PUT    ", _stats(list(yp_te[idx])))
        rng = random.Random(3)
        coin = [yc_te[i] if rng.random() < 0.5 else yp_te[i] for i in idx]
        print("  COIN FLIP     ", _stats(coin))

    print(f"\nchosen alpha {alpha}")
    report("TUNE period, all moments", list(range(len(rows_te))))

    scored = sorted(OUT.glob("scored_*_tune.jsonl"))
    if scored:
        llm = {json.loads(x)["id"]: json.loads(x) for x in scored[-1].open()}
        idx = [i for i, (s, *_) in enumerate(rows_te) if s["id"] in llm]
        report(f"the {len(idx)} moments the LLM was asked", idx)
        traded = [r for r in llm.values() if r.get("filled") and r.get("valid")]
        print("  LLM (own contract + plan)", _stats([r["pnl_pct"] for r in traded]))
        same = [r[f"base_{r['right']}"] for r in traded if r.get(f"base_{r['right']}") is not None]
        print("  LLM direction, standard trade", _stats(same))

    top = sorted(zip(names, wc[:-1] - wp[:-1], strict=True), key=lambda t: -abs(t[1]))[:8]
    print("\nstrongest features (call-minus-put weight, standardized):")
    for n, w in top:
        print(f"  {n:20} {w:+.3f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["labels", "fit"])
    ap.add_argument("--split", default="train", choices=["train", "tune"])
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    if a.cmd == "labels":
        labels(a.split, a.workers)
    else:
        fit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
