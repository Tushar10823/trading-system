"""
The boards' tunable settings: the defaults below, or the set you approved from
the daily tuning report, one file per market:

  us   output/tuning_approved.json         (tuner.py, US board)
  in   output/tuning_approved_india.json   (tuner_india.py, NSE board)

Shared settings:
  threshold       indicator score needed for BUY (>= +threshold) or SELL (<= -threshold),
                  on both the 30-minute and 5-minute charts
  direction       "both", "long" (no new SELL calls) or "short" (no new BUY calls)
  stop_atr        stop distance as a multiple of the 30-minute ATR
  target_atr      target distance as a multiple of the 30-minute ATR
  max_target_pct  cap on the target distance (whippy names keep their wider cap)
  skip_open       no new calls in the first half hour after the open
                  (US: before 10:30 New York; NSE: before 10:15 IST)
  drop            one indicator left out of the score, or None
NSE board only:
  horizon_mult    target capped at this many times a typical 30-minute bar's range
                  (None: no cap), so it can be reached inside one window
  box_filter      hold when the last hour of 5-minute bars stayed inside the stop/target box
  hold_min        minutes a paper trade (and a scorecard call) gets to reach its stop or target
                  before it is closed at the market (30 = the original one-window rule)

With nothing approved, the defaults are the boards' original constants and they
behave exactly as before.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from json_store import write_json_atomic

OUTPUT = Path(__file__).resolve().parent / "output"

DEFAULTS: dict[str, Any] = {
    "threshold": 1.0,
    "direction": "both",
    "stop_atr": 0.80,
    "target_atr": 0.70,
    "max_target_pct": 0.004,
    "skip_open": False,
    "drop": None,
}
MARKETS: dict[str, dict[str, Any]] = {
    "us": {"file": OUTPUT / "tuning_approved.json", "defaults": dict(DEFAULTS)},
    "in": {"file": OUTPUT / "tuning_approved_india.json",
           "defaults": {**DEFAULTS, "horizon_mult": 0.35, "box_filter": True, "hold_min": 30}},
}
APPROVED_FILE = MARKETS["us"]["file"]  # the US file, kept under its old name

_cache: dict[str, dict[str, Any]] = {}


def _file(market: str) -> Path:
    return APPROVED_FILE if market == "us" else MARKETS[market]["file"]


def defaults(market: str = "us") -> dict[str, Any]:
    return dict(MARKETS[market]["defaults"])


def current(market: str = "us") -> dict[str, Any]:
    """Approved settings if any (re-read when the file changes), else the defaults."""
    base = defaults(market)
    path = _file(market)
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        _cache.pop(market, None)
        return base
    cached = _cache.get(market)
    if not cached or cached["mtime"] != mtime or cached["path"] != path:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            params = {**base, **{k: v for k, v in doc.get("params", {}).items() if k in base}}
        except (OSError, json.JSONDecodeError):
            params = base
        cached = _cache[market] = {"mtime": mtime, "path": path, "params": params}
    return dict(cached["params"])


def approved_info(market: str = "us") -> dict[str, Any] | None:
    try:
        return json.loads(_file(market).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def approve(params: dict[str, Any], note: str = "", market: str = "us") -> dict[str, Any]:
    base = defaults(market)
    clean = {k: params[k] for k in base if k in params}
    doc = {"market": market, "params": {**base, **clean},
           "approved_at": datetime.now(timezone.utc).isoformat(), "note": note}
    write_json_atomic(_file(market), doc)
    return doc


def revert(market: str = "us") -> None:
    _file(market).unlink(missing_ok=True)


def sl_tp(price: float, atr: float, symbol: str, p: dict[str, Any] | None = None) -> tuple[float, float]:
    """Stop and target as fractions of price: intraday_calls.sl_tp_pct with tunable multipliers."""
    import intraday_calls as ic

    p = p or current()
    if price <= 0 or atr <= 0:
        return ic.STOP_LOSS_PCT, ic.TAKE_PROFIT_PCT
    whippy = str(symbol).upper() in ic.WHIPPY_SYMBOLS
    max_stop = ic.WHIPPY_MAX_STOP_PCT if whippy else ic.MAX_STOP_PCT
    max_tgt = max(ic.WHIPPY_MAX_TARGET_PCT, p["max_target_pct"]) if whippy else p["max_target_pct"]
    stop_pct = ic.clip_pct(p["stop_atr"] * atr / price, ic.MIN_STOP_PCT, max_stop)
    target_pct = ic.clip_pct(p["target_atr"] * atr / price, ic.MIN_TARGET_PCT, max_tgt)
    if target_pct < stop_pct * 1.1:
        target_pct = ic.clip_pct(stop_pct * 1.15, ic.MIN_TARGET_PCT, max_tgt)
    return stop_pct, target_pct


def hold_minutes(market: str = "in") -> int:
    """How long a trade gets before it is closed at the market (NSE board only; 30 elsewhere)."""
    try:
        return int(current(market).get("hold_min") or 30)
    except (KeyError, TypeError, ValueError):
        return 30


def horizon_target(target_pct: float, price: float, typical_range: float, p: dict[str, Any]) -> float:
    """NSE horizon rule: target no further than horizon_mult x a typical 30-minute bar (min 0.10%)."""
    if p.get("horizon_mult") is None or price <= 0 or typical_range <= 0:
        return target_pct
    return min(target_pct, max(0.0010, min(p["horizon_mult"] * typical_range / price, target_pct)))
