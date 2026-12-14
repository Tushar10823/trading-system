"""
Scorecards for the boards' calls: did each BUY / SELL actually work?

One scorecard per market:
  US      calls from the US board, graded on Alpaca IEX 1-minute bars,
          recorded only while NYSE is open (nyse_calendar.py)
  INDIA   calls from the NSE board, graded on Yahoo .NS 1-minute bars,
          recorded only during NSE hours (09:15-15:30 IST, weekdays)

Every new BUY or SELL is recorded with its entry, stop and target. Once its
30-minute window has passed, the 1-minute bars of that window are replayed:

  target   the target traded before the stop            -> win
  stop     the stop traded first (or both in one bar)    -> loss
  timeout  neither traded; the 30-minute close decides  -> win if it moved
           the called way, else loss

Moves are per share in the called direction. "After costs" subtracts the
market's round-trip cost per call (US 0.02% a side; NSE 0.08% a side for
large caps and 0.20% for the Rs 1,000 small-name sleeve, as the paper books
charge). Calls made while the market is closed are not recorded.

The module-level functions (record, grade, update, summary) are the US card,
as before; INDIA is the NSE one.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, time as dtime, timedelta, timezone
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


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rows(df: Any, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Bars that start inside [start, end), oldest first."""
    rows = []
    for r in df.itertuples(index=False):
        ts = r.date.to_pydatetime() if hasattr(r.date, "to_pydatetime") else r.date
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if start <= ts < end:
            rows.append({"time": ts, "high": float(r.high), "low": float(r.low), "close": float(r.close)})
    return rows


def alpaca_1min_bars(symbol: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """US: 1-minute IEX bars of the call's window."""
    from market_data import fetch_intraday_bars

    return _rows(fetch_intraday_bars(symbol, minutes=1, lookback_days=2, min_bars=1), start, end)


def yahoo_nse_1min_bars(symbol: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """NSE: 1-minute Yahoo bars of the call's window (Yahoo keeps about 7 days of them)."""
    from india_market_data import fetch_intraday_bars

    return _rows(fetch_intraday_bars(symbol, minutes=1, lookback_days=7, min_bars=1), start, end)


def nse_is_open(now: datetime | None = None) -> bool:
    now = (now or datetime.now(IST)).astimezone(IST)
    return now.weekday() < 5 and dtime(9, 15) <= now.time() < dtime(15, 30)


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


def _stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    wins = sum(1 for r in rows if r.get("result") == "win")
    nets = [r.get("move_pct", 0) - 2 * r.get("cost_bps", 0) / 100 for r in rows]
    net_wins = sum(1 for x in nets if x > 0)
    return {
        "calls": n,
        "wins": wins,
        "win_rate": round(100 * wins / n, 1) if n else None,
        # A win that the round-trip costs turn into a loss is not a win for the account.
        "net_wins": net_wins,
        "net_win_rate": round(100 * net_wins / n, 1) if n else None,
        "targets": sum(1 for r in rows if r["status"] == "target"),
        "stops": sum(1 for r in rows if r["status"] == "stop"),
        "timeouts": sum(1 for r in rows if r["status"] == "timeout"),
        "avg_move_pct": round(sum(r.get("move_pct", 0) for r in rows) / n, 3) if n else None,
        "avg_net_pct": round(sum(nets) / n, 3) if n else None,
    }


class Scorecard:
    def __init__(self, market: str, label: str, path: Path, is_open: Callable[[datetime], bool],
                 fetch: BarsFetcher, tz: ZoneInfo, tz_label: str, cost_bps: Callable[[dict[str, Any]], float],
                 closed_reason: Callable[[], str], window: Callable[[], int] = lambda: WINDOW_MIN):
        self.market, self.label, self.path = market, label, path
        self.is_open, self.fetch, self.tz, self.tz_label = is_open, fetch, tz, tz_label
        self.cost_bps, self.closed_reason = cost_bps, closed_reason
        self.window = window  # minutes each call gets before it is graded

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {"calls": []}

    def _save(self, data: dict[str, Any]) -> None:
        data["calls"] = data["calls"][-MAX_RECORDS:]
        write_json_atomic(self.path, data)

    def record(self, calls: list[dict[str, Any]], now: datetime | None = None) -> int:
        """Add each new BUY / SELL (not already open for that symbol and side). Returns how many."""
        now = now or datetime.now(timezone.utc)
        if not self.is_open(now):
            return 0
        data = self._load()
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
                "sleeve": c.get("sleeve", ""),
                "cost_bps": self.cost_bps(c),
                "window_min": int(self.window()),
                "status": "open",
            })
            open_keys.add((sym, action))
            added += 1
        if added:
            self._save(data)
        return added

    def grade(self, now: datetime | None = None, fetch: BarsFetcher | None = None) -> int:
        """Score every open call whose 30-minute window is over. Returns how many were graded."""
        now = now or datetime.now(timezone.utc)
        fetch = fetch or self.fetch
        data = self._load()
        graded = 0
        for call in data["calls"]:
            if call["status"] != "open":
                continue
            start = datetime.fromisoformat(call["called_at"])
            end = start + timedelta(minutes=int(call.get("window_min") or WINDOW_MIN))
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
            self._save(data)
        return graded

    def update(self, calls: list[dict[str, Any]]) -> str:
        """Grade what is due, then record this scan's new calls. One line for the board's log."""
        graded = self.grade()
        added = self.record(calls)
        return f"scorecard: {added} new call(s) recorded, {graded} graded"

    def summary(self) -> dict[str, Any]:
        data = self._load()
        done = [c for c in data["calls"] if c["status"] in ("target", "stop", "timeout")]
        for c in done:  # calls recorded before costs were stored
            c.setdefault("cost_bps", self.cost_bps(c))
        by: dict[str, dict[str, list]] = {"symbol": defaultdict(list), "side": defaultdict(list), "hour": defaultdict(list)}
        for c in done:
            by["symbol"][c["symbol"]].append(c)
            by["side"][c["action"]].append(c)
            by["hour"][datetime.fromisoformat(c["called_at"]).astimezone(self.tz).strftime("%H:00")].append(c)
        recent = []
        for c in reversed(data["calls"][-60:]):
            at = datetime.fromisoformat(c["called_at"]).astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
            recent.append({**c, "called_ist": at})
        return {
            "market": self.market,
            "label": self.label,
            "hour_label": self.tz_label,
            "market_open": self.is_open(datetime.now(timezone.utc)),
            "closed_reason": self.closed_reason(),
            "window_min": int(self.window()),
            "overall": _stats(done),
            "open": sum(1 for c in data["calls"] if c["status"] == "open"),
            "by_symbol": {k: _stats(v) for k, v in sorted(by["symbol"].items())},
            "by_side": {k: _stats(v) for k, v in sorted(by["side"].items())},
            "by_hour": {k: _stats(v) for k, v in sorted(by["hour"].items())},
            # Kept for callers that read the old name.
            "by_hour_ny": {k: _stats(v) for k, v in sorted(by["hour"].items())} if self.market == "us" else {},
            "recent": recent,
        }


def _nse_closed_reason() -> str:
    now = datetime.now(IST)
    if nse_is_open(now):
        return ""
    return "weekend" if now.weekday() >= 5 else "outside NSE hours (09:15 to 15:30 IST)"


US = Scorecard("us", "US", SCORECARD_FILE, nyse_calendar.is_open, alpaca_1min_bars, ET, "New York",
               lambda c: 2.0, nyse_calendar.closed_reason)
INDIA = Scorecard("in", "India (NSE)", OUTPUT / "call_scorecard_india.json", nse_is_open, yahoo_nse_1min_bars, IST, "IST",
                  lambda c: 20.0 if c.get("sleeve") == "small" else 8.0, _nse_closed_reason,
                  window=lambda: __import__("tuning").hold_minutes("in"))  # the tuned NSE hold time


# The US card through the old module-level names.
def record(calls: list[dict[str, Any]], now: datetime | None = None) -> int:
    return US.record(calls, now)


def grade(now: datetime | None = None, fetch: BarsFetcher | None = None) -> int:
    return US.grade(now, fetch)


def update(calls: list[dict[str, Any]]) -> str:
    return US.update(calls)


def summary() -> dict[str, Any]:
    return US.summary()
