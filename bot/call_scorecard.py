"""
Scorecard for the US board's calls: did each BUY / SELL actually work?

Every new BUY or SELL the board makes during market hours is recorded with
its entry, stop and target. Once its 30-minute window has passed, the
1-minute bars for that window are replayed:

  target   the target traded before the stop            -> win
  stop     the stop traded first (or both in one bar)    -> loss
  timeout  neither traded; the 30-minute close decides  -> win if it moved
           the called way, else loss

Returns are per share in the called direction, gross of costs. Calls made
while the market is closed are not recorded (stale bars). Stored in
output/call_scorecard.json; summary() feeds the app's Scorecard tab.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import nyse_calendar
from json_store import write_json_atomic

OUTPUT = Path(__file__).resolve().parent / "output"
SCORECARD_FILE = OUTPUT / "call_scorecard.json"
WINDOW_MIN = 30
MAX_RECORDS = 2000
NO_DATA_GIVE_UP_MIN = 24 * 60
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

BarsFetcher = Callable[[str, datetime, datetime], list[dict[str, Any]]]


def _load() -> dict[str, Any]:
    try:
        return json.loads(SCORECARD_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"calls": []}


def _save(data: dict[str, Any]) -> None:
    data["calls"] = data["calls"][-MAX_RECORDS:]
    write_json_atomic(SCORECARD_FILE, data)


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def alpaca_1min_bars(symbol: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """1-minute IEX bars with start < time <= end, oldest first."""
    from market_data import fetch_intraday_bars

    df = fetch_intraday_bars(symbol, minutes=1, lookback_days=2, min_bars=1)
    rows = []
    for r in df.itertuples(index=False):
        ts = r.date.to_pydatetime() if hasattr(r.date, "to_pydatetime") else r.date
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if start < ts <= end:
            rows.append({"time": ts, "high": float(r.high), "low": float(r.low), "close": float(r.close)})
    return rows


def record(calls: list[dict[str, Any]], now: datetime | None = None) -> int:
    """Add each new BUY / SELL (not already open for that symbol and side). Returns how many."""
    now = now or datetime.now(timezone.utc)
    if not nyse_calendar.is_open(now):
        return 0
    data = _load()
    open_keys = {(c["symbol"], c["action"]) for c in data["calls"] if c["status"] == "open"}
    added = 0
    for c in calls:
        action = str(c.get("action", "")).upper()
        sym = str(c.get("symbol", "")).upper()
        entry, stop, target = _num(c.get("entry") or c.get("price")), _num(c.get("stop")), _num(c.get("target"))
        if action not in ("BUY", "SELL") or not sym or None in (entry, stop, target):
            continue
        if (sym, action) in open_keys:
            continue
        data["calls"].append({
            "symbol": sym,
            "action": action,
            "entry": entry,
            "stop": stop,
            "target": target,
            "called_at": now.isoformat(),
            "note": c.get("confidence", ""),
            "status": "open",
        })
        open_keys.add((sym, action))
        added += 1
    if added:
        _save(data)
    return added


def grade_one(call: dict[str, Any], bars: list[dict[str, Any]]) -> dict[str, Any]:
    """Outcome fields for one call from its window's 1-minute bars (oldest first)."""
    buy = call["action"] == "BUY"
    entry, stop, target = call["entry"], call["stop"], call["target"]
    status, exit_px = "timeout", bars[-1]["close"]
    for b in bars:
        hit_stop = b["low"] <= stop if buy else b["high"] >= stop
        hit_target = b["high"] >= target if buy else b["low"] <= target
        if hit_stop:  # a bar that spans both counts as the stop: no way to know the order
            status, exit_px = "stop", stop
            break
        if hit_target:
            status, exit_px = "target", target
            break
    move = (exit_px - entry) if buy else (entry - exit_px)
    return {
        "status": status,
        "result": "win" if status == "target" or (status == "timeout" and move > 0) else "loss",
        "exit": round(exit_px, 4),
        "move": round(move, 4),
        "move_pct": round(100 * move / entry, 3) if entry else 0.0,
        "graded_at": datetime.now(timezone.utc).isoformat(),
    }


def grade(now: datetime | None = None, fetch: BarsFetcher = alpaca_1min_bars) -> int:
    """Score every open call whose 30-minute window is over. Returns how many were graded."""
    now = now or datetime.now(timezone.utc)
    data = _load()
    graded = 0
    for call in data["calls"]:
        if call["status"] != "open":
            continue
        start = datetime.fromisoformat(call["called_at"])
        end = start + timedelta(minutes=WINDOW_MIN)
        if now < end:
            continue
        try:
            bars = fetch(call["symbol"], start, end)
        except Exception as exc:  # noqa: BLE001
            bars, call["error"] = [], str(exc)[:200]
        if bars:
            call.update(grade_one(call, bars))
            call.pop("error", None)
            graded += 1
        elif now - start > timedelta(minutes=NO_DATA_GIVE_UP_MIN):
            call.update({"status": "no_data", "result": "", "graded_at": now.isoformat()})
            graded += 1
    if graded:
        _save(data)
    return graded


def update(calls: list[dict[str, Any]]) -> str:
    """Grade what is due, then record this scan's new calls. One line for the board's log."""
    graded = grade()
    added = record(calls)
    return f"scorecard: {added} new call(s) recorded, {graded} graded"


def _stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    wins = sum(1 for r in rows if r.get("result") == "win")
    return {
        "calls": n,
        "wins": wins,
        "win_rate": round(100 * wins / n, 1) if n else None,
        "targets": sum(1 for r in rows if r["status"] == "target"),
        "stops": sum(1 for r in rows if r["status"] == "stop"),
        "timeouts": sum(1 for r in rows if r["status"] == "timeout"),
        "avg_move_pct": round(sum(r.get("move_pct", 0) for r in rows) / n, 3) if n else None,
    }


def summary() -> dict[str, Any]:
    data = _load()
    done = [c for c in data["calls"] if c["status"] in ("target", "stop", "timeout")]
    by: dict[str, dict[str, list]] = {"symbol": defaultdict(list), "side": defaultdict(list), "hour_ny": defaultdict(list)}
    for c in done:
        by["symbol"][c["symbol"]].append(c)
        by["side"][c["action"]].append(c)
        hour = datetime.fromisoformat(c["called_at"]).astimezone(ET).strftime("%H:00")
        by["hour_ny"][hour].append(c)
    recent = []
    for c in reversed(data["calls"][-60:]):
        at = datetime.fromisoformat(c["called_at"]).astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
        recent.append({**c, "called_ist": at})
    return {
        "window_min": WINDOW_MIN,
        "overall": _stats(done),
        "open": sum(1 for c in data["calls"] if c["status"] == "open"),
        "by_symbol": {k: _stats(v) for k, v in sorted(by["symbol"].items())},
        "by_side": {k: _stats(v) for k, v in sorted(by["side"].items())},
        "by_hour_ny": {k: _stats(v) for k, v in sorted(by["hour_ny"].items())},
        "recent": recent,
    }
