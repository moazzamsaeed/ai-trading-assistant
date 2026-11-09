"""scripts/pin_risk_monitor.py — close-time pin alert."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "pin_risk_monitor", Path(__file__).resolve().parents[1] / "scripts" / "pin_risk_monitor.py")
pin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin)

EXTRA = {"short_put": "SPY261109P00741000", "short_call": "SPY261109C00754000"}


def _setup(monkeypatch, spot, extra, decision="unknown"):
    monkeypatch.setattr(pin, "_todays_condor", lambda: (204, None, None, json.dumps(extra)))

    async def fake_spot():
        return spot
    monkeypatch.setattr(pin, "_spot", fake_spot)
    monkeypatch.setattr(pin, "_smart_close_decision", lambda tid: decision)


def test_spot_reads_the_latest_bar_not_the_opening_ones(monkeypatch):
    """get_recent_bars applies `limit` from 09:30, so a small limit returned the
    opening bars (2026-11-09: alerted SPY 742.30 at 15:47 with SPY ~753)."""
    seen = {}

    async def fake_bars(symbol, *, timeframe_minutes, limit):
        seen["limit"] = limit
        return [SimpleNamespace(close=742.30), SimpleNamespace(close=753.63)]
    monkeypatch.setattr(pin.ac, "get_recent_bars", fake_bars)
    assert asyncio.run(pin._spot()) == 753.63
    assert seen["limit"] >= 390   # a full RTH session of 1-min bars


def test_near_short_already_bought_back_reports_closed(monkeypatch):
    """#204 (2026-11-09): the profit target bought back the 754C single-leg; with SPY
    near 754 into the close that is a caught pin, not 'couldn't read the decision'."""
    extra = {**EXTRA, "assignment_legs_closed": [
        {"occ": "SPY261109C00754000", "side": "call", "status": "filled", "fill": "0.27"}]}
    _setup(monkeypatch, 753.63, extra)
    msg = asyncio.run(pin.close_mode())
    assert "CAUGHT" in msg and "Couldn't read" not in msg


def test_near_short_still_open_is_still_flagged(monkeypatch):
    # the call was bought back, but SPY is near the still-open 741 put
    extra = {**EXTRA, "assignment_legs_closed": [
        {"occ": "SPY261109C00754000", "side": "call", "status": "filled", "fill": "0.27"}]}
    _setup(monkeypatch, 741.50, extra)
    assert "Couldn't read" in asyncio.run(pin.close_mode())


def test_unfilled_leg_out_does_not_count_as_closed(monkeypatch):
    extra = {**EXTRA, "assignment_legs_closed": [
        {"occ": "SPY261109C00754000", "side": "call", "status": "canceled"}]}
    _setup(monkeypatch, 753.63, extra)
    assert "CAUGHT" not in asyncio.run(pin.close_mode())


def test_comfortably_inside_stays_quiet(monkeypatch):
    _setup(monkeypatch, 747.0, EXTRA)
    assert asyncio.run(pin.close_mode()) is None
