"""
The US board's tunable settings: the defaults below, or the set you approved
from the daily tuning report (output/tuning_approved.json).

  threshold       indicator score needed for BUY (>= +threshold) or SELL (<= -threshold),
                  on both the 30-minute and 5-minute charts
  direction       "both", "long" (no new SELL calls) or "short" (no new BUY calls)
  stop_atr        stop distance as a multiple of the 30-minute ATR
  target_atr      target distance as a multiple of the 30-minute ATR
  max_target_pct  cap on the target distance (whippy names keep their wider cap)
  skip_open       no new calls before 10:30 New York (the noisy first hour's first half)
  drop            one indicator left out of the score, or None

intraday_calls.analyze_symbol and tuner.py both read these, so the replay and
the live bot follow the same rules. With nothing approved, the defaults are the
bot's original constants and it behaves exactly as before.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from json_store import write_json_atomic

APPROVED_FILE = Path(__file__).resolve().parent / "output" / "tuning_approved.json"

DEFAULTS: dict[str, Any] = {
    "threshold": 1.0,
    "direction": "both",
    "stop_atr": 0.80,
    "target_atr": 0.70,
    "max_target_pct": 0.004,
    "skip_open": False,
    "drop": None,
}

_cache: dict[str, Any] = {"mtime": None, "params": dict(DEFAULTS)}


def current() -> dict[str, Any]:
    """Approved settings if any (re-read when the file changes), else the defaults."""
    try:
        mtime = APPROVED_FILE.stat().st_mtime
    except FileNotFoundError:
        _cache.update(mtime=None, params=dict(DEFAULTS))
        return dict(DEFAULTS)
    if mtime != _cache["mtime"]:
        try:
            doc = json.loads(APPROVED_FILE.read_text(encoding="utf-8"))
            params = {**DEFAULTS, **{k: v for k, v in doc.get("params", {}).items() if k in DEFAULTS}}
        except (OSError, json.JSONDecodeError):
            params = dict(DEFAULTS)
        _cache.update(mtime=mtime, params=params)
    return dict(_cache["params"])


def approved_info() -> dict[str, Any] | None:
    try:
        return json.loads(APPROVED_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def approve(params: dict[str, Any], note: str = "") -> dict[str, Any]:
    clean = {k: params[k] for k in DEFAULTS if k in params}
    doc = {"params": {**DEFAULTS, **clean}, "approved_at": datetime.now(timezone.utc).isoformat(), "note": note}
    write_json_atomic(APPROVED_FILE, doc)
    return doc


def revert() -> None:
    APPROVED_FILE.unlink(missing_ok=True)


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
