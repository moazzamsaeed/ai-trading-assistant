"""Our own historical option bid/ask record.

Alpaca sells historical option bars and trades but NOT historical quotes, and the
entry spread is one of the biggest drivers of real P&L. So every chain we fetch is
appended here, gzipped JSONL, one file per day:

    data/option_quotes/YYYY-MM-DD.jsonl.gz
    {"ts": iso, "ticker": "NVDA", "spot": 135.9, "src": "scan|recorder",
     "q": [[occ, bid, ask, iv|null, delta|null], ...]}

iv/delta are Alpaca's (OPRA greeks) as received — before any Black-Scholes fill-in.
Best-effort: a write failure is logged, never raised.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

from trademaster.logging import get_logger
from trademaster.timeutils import to_et

log = get_logger(__name__)

ROOT = Path("data/option_quotes")


def _f(v):
    return float(v) if v is not None else None


def record_chain(ticker: str, spot: float, chain, *, now: datetime | None = None,
                 src: str = "scan", root: Path = ROOT) -> int:
    now = now or datetime.now(UTC)
    rows = [[q.occ_symbol, _f(q.bid), _f(q.ask), _f(q.implied_volatility), _f(q.delta)]
            for q in chain or []]
    if not rows:
        return 0
    try:
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{to_et(now):%Y-%m-%d}.jsonl.gz"
        line = json.dumps({"ts": now.isoformat(), "ticker": ticker, "spot": round(spot, 4),
                           "src": src, "q": rows}, separators=(",", ":"))
        with gzip.open(path, "at") as fh:
            fh.write(line + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("option_quote_log_failed", ticker=ticker, error=str(e))
        return 0
    return len(rows)


def read_day(day: str, root: Path = ROOT):
    """Yield the records of one day (for analysis)."""
    path = root / f"{day}.jsonl.gz"
    if not path.exists():
        return
    with gzip.open(path, "rt") as fh:
        for line in fh:
            yield json.loads(line)
