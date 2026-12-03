"""scripts/shadow_skipped_days.py — classify skipped condor days, rebuild live strikes."""
from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "shadow_skipped_days",
    Path(__file__).resolve().parents[1] / "scripts" / "shadow_skipped_days.py")
shadow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shadow)

D = date(2026, 12, 2)
ADX_HOLD = ("2026-12-02 15:00:00.7", "hold",
            "vrp_condor_v2: trending (prior ADX 35.5 ≥ 27) — stand aside",
            json.dumps({"spy_mid": "739.0", "vix1d": "22.0", "prior_adx": "35.47"}))
VIX_HOLD = ("2026-11-19 15:00:00", "hold",
            "vrp_condor_v2: vol too rich (VIX1D 65.5 ≥ 35) — stand aside", "{}")


def _db(monkeypatch, rows, trade=None):
    monkeypatch.setattr(shadow, "_decision_rows", lambda d: rows)
    monkeypatch.setattr(shadow, "_condor_trade", lambda d: trade)


def test_normal_trade_is_not_shadowed(monkeypatch):
    _db(monkeypatch, [], trade=(208, -2380.0, json.dumps({"short_put": "x"})))
    assert shadow.classify(D, lambda d: None)["kind"] == "traded"


def test_forced_trade_keeps_the_filter_it_overrode(monkeypatch):
    _db(monkeypatch, [ADX_HOLD], trade=(210, None, json.dumps({"forced_override": "adx_gate"})))
    c = shadow.classify(D, lambda d: None)
    assert (c["kind"], c["filter"]) == ("forced", "adx")


def test_hold_reasons_map_to_filters(monkeypatch):
    _db(monkeypatch, [VIX_HOLD])
    assert shadow.classify(D, lambda d: None)["filter"] == "vix"
    _db(monkeypatch, [ADX_HOLD])
    assert shadow.classify(D, lambda d: None)["filter"] == "adx"


def test_blackout_day_has_no_engine_row(monkeypatch):
    """The entry job returns before the engine runs on a blackout day."""
    _db(monkeypatch, [])
    assert shadow.classify(D, lambda d: "FOMC Decision")["filter"] == "event"


def test_silent_day_is_flagged_not_treated_as_a_filter(monkeypatch):
    """2026-11-20..25: daemon not running — no row, not a blackout."""
    _db(monkeypatch, [])
    assert shadow.classify(D, lambda d: None)["filter"] == "no_decision"


def test_engine_strikes_match_the_live_engine():
    """#210 (2026-12-02 10:13 ET): spot 739.615, VIX1D 22.47 → EM $9.87 → 730/735-745/750."""
    row = ("2026-12-02 15:13:43.090", "open", "",
           json.dumps({"spy_mid": "739.615", "vix1d": "22.47"}))
    assert shadow.engine_strikes(row) == [730, 735, 745, 750]


def test_engine_strikes_none_without_recorded_inputs():
    assert shadow.engine_strikes(None) is None
    assert shadow.engine_strikes(VIX_HOLD) is None
