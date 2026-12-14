"""
Daily tuning report for the NSE board: the India counterpart of tuner.py.

  python tuner_india.py      # build output/tuning_report_india.json (several minutes)

Same idea as the US report, with the NSE board's own rules:
  1. Replay ~5 weeks: at every half hour of the session (09:45 to 15:10 IST,
     the last half hour before the 20-minute flatten window), recompute the
     30-minute and 5-minute indicator labels like india_intraday_calls.analyze_symbol,
     from Yahoo .NS bars that had finished by then.
  2. The live rules apply: the horizon cap on targets, the 5-minute box filter,
     the whippy-name rule, and india_risk's cost rule (a target that cannot
     cover the round trip never trades).
  3. Grade each call on the 5-minute bars of its hold time (hold_min: 30, 90 or
     240 minutes, never past 15:20 IST) (Yahoo keeps only
     ~7 days of 1-minute NSE bars, but ~60 days of 5-minute ones). A 5-minute
     bar touching both stop and target counts as the stop. Costs: 0.08% a side
     for large caps, 0.20% for the Rs 1,000 small-name sleeve.
  4. tuner.walk_forward: best setting on the older days, judged on the newest
     days next to the current settings; you approve before the live bot changes.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

import tuning
from call_scorecard import IST, grade_one
from intraday_calls import STRONG_BUY_SCORE, STRONG_SELL_SCORE, WHIPPY_SYMBOLS, decide_call
from json_store import write_json_atomic
from tuner import _labels, _signal, stats, walk_forward

OUTPUT = Path(__file__).resolve().parent / "output"
REPORT_FILE = OUTPUT / "tuning_report_india.json"
REPLAY_DAYS = 35
WINDOW_MIN = 30          # the shortest hold
MAX_HOLD_MIN = 240       # each decision keeps up to this many minutes of bars
LAST_EXIT = (15, 20)     # trades still open are closed here, before the 15:30 flatten
COST_BPS = {"large": 8.0, "small": 20.0}
BOX_SHARE = 0.85

# 14 Dec 2026 lesson: 30-minute targets capped near 0.1-0.2% (below the 0.16% round trip)
# against 0.4% stops lost on almost every trade. The grid now also tries bigger targets,
# no horizon cap and longer holds, so the tuner can find trades worth their costs.
GRID: dict[str, list[Any]] = {
    "threshold": [1.0, 2.0, 3.0],
    "direction": ["both", "long", "short"],
    "stop_atr": [0.8, 1.2, 2.0],
    "target_atr": [0.7, 1.5, 3.0],
    "max_target_pct": [0.004, 0.015],
    "horizon_mult": [0.35, None],
    "box_filter": [True, False],
    "skip_open": [False, True],
    "drop": [None, "Bollinger Bands(20,2)", "Volume vs 20d avg"],
    "hold_min": [30, 90, 240],
}


def decision_times(day) -> list[datetime]:
    """09:45, 10:15 ... 14:45 IST on weekdays (no new calls inside the last 20 minutes)."""
    if day.weekday() >= 5:
        return []
    t = datetime.combine(day, datetime.min.time(), IST).replace(hour=9, minute=45)
    last = datetime.combine(day, datetime.min.time(), IST).replace(hour=15, minute=10)
    out = []
    while t <= last:
        out.append(t)
        t += timedelta(minutes=30)
    return out


def build_decisions(symbols: list[str], now: datetime | None = None, log=print) -> list[dict[str, Any]]:
    from india_intraday_calls import sleeve_for
    from india_market_data import fetch_intraday_bars
    from indicators import evaluate_all
    from intraday_calls import atr_value, median_bar_range

    now = now or datetime.now(timezone.utc)
    start = pd.Timestamp(now - timedelta(days=REPLAY_DAYS))
    decisions: list[dict[str, Any]] = []
    for sym in symbols:
        try:
            df30 = fetch_intraday_bars(sym, minutes=30, lookback_days=60, min_bars=40)
            df5 = fetch_intraday_bars(sym, minutes=5, lookback_days=60, min_bars=40)
        except Exception as exc:  # noqa: BLE001
            log(f"  {sym}: no data ({exc})")
            continue
        end30 = df30["date"] + pd.Timedelta(minutes=30)
        end5 = df5["date"] + pd.Timedelta(minutes=5)
        days = sorted({d.astimezone(IST).date() for d in df5["date"] if d >= start})
        sleeve = sleeve_for(sym)
        n = 0
        for day in days:
            for t_ist in decision_times(day):
                t = pd.Timestamp(t_ist.astimezone(timezone.utc))
                if t + pd.Timedelta(minutes=WINDOW_MIN) > pd.Timestamp(now):
                    continue
                s30 = df30[end30 <= t].tail(200)
                s5 = df5[end5 <= t].tail(300)
                stop_at = min(t + pd.Timedelta(minutes=MAX_HOLD_MIN),
                              pd.Timestamp(t_ist.replace(hour=LAST_EXIT[0], minute=LAST_EXIT[1]).astimezone(timezone.utc)))
                path = df5[(df5["date"] >= t) & (df5["date"] < stop_at)]
                if len(s30) < 40 or len(s5) < 40 or path.empty:
                    continue
                last12 = s5.tail(12)
                decisions.append({
                    "symbol": sym,
                    "sleeve": sleeve,
                    "t": t_ist,
                    "day": day.isoformat(),
                    "price": float(s5["close"].iloc[-1]),
                    "atr": atr_value(s30),
                    "typical": median_bar_range(s30, 20),
                    "span": float(last12["high"].max() - last12["low"].min()) if len(s5) >= 12 else None,
                    "l30": _labels(evaluate_all(s30)),
                    "l5": _labels(evaluate_all(s5)),
                    "path": [{"high": float(h), "low": float(lo), "close": float(c)}
                             for h, lo, c in zip(path["high"], path["low"], path["close"])],
                })
                n += 1
        log(f"  {sym}: {n} decision points")
    return decisions


def plan(dec: dict[str, Any], p: dict[str, Any]) -> tuple[str, float, float]:
    """(action, stop_pct, target_pct) with the NSE board's rules and these settings."""
    s30 = sum(v for k, v in dec["l30"].items() if k != p["drop"])
    s5 = sum(v for k, v in dec["l5"].items() if k != p["drop"])
    action, _ = decide_call({"signal": _signal(s30, p["threshold"])}, {"signal": _signal(s5, p["threshold"])})
    stop_pct, target_pct = tuning.sl_tp(dec["price"], dec["atr"], dec["symbol"], p)
    target_pct = tuning.horizon_target(target_pct, dec["price"], dec["typical"], p)
    if dec["symbol"] in WHIPPY_SYMBOLS:
        if action == "SELL" and (s30 > STRONG_SELL_SCORE or s5 > STRONG_SELL_SCORE):
            action = "HOLD"
        elif action == "BUY" and (s30 < STRONG_BUY_SCORE or s5 < STRONG_BUY_SCORE):
            action = "HOLD"
    if action in ("BUY", "SELL") and p["box_filter"] and dec["span"] is not None:
        if dec["span"] < dec["price"] * (stop_pct + target_pct) * BOX_SHARE:
            action = "HOLD"
    if action not in ("BUY", "SELL"):
        return "HOLD", stop_pct, target_pct
    if (p["direction"] == "long" and action == "SELL") or (p["direction"] == "short" and action == "BUY"):
        return "HOLD", stop_pct, target_pct
    if p["skip_open"] and (dec["t"].hour, dec["t"].minute) == (9, 45):
        return "HOLD", stop_pct, target_pct
    # india_risk: the target's profit must cover the round-trip costs.
    cost = COST_BPS[dec["sleeve"]] / 10_000
    if target_pct < cost * (2 + target_pct):
        return "HOLD", stop_pct, target_pct
    return action, stop_pct, target_pct


def simulate(decisions: list[dict[str, Any]], p: dict[str, Any], memo: dict) -> list[dict[str, Any]]:
    trades = []
    busy: dict[str, datetime] = {}
    for dec in decisions:
        if busy.get(dec["symbol"]) and dec["t"] < busy[dec["symbol"]]:
            continue
        action, stop_pct, target_pct = plan(dec, p)
        if action == "HOLD":
            continue
        hold = int(p.get("hold_min") or WINDOW_MIN)
        bars = dec["path"][: max(1, hold // 5)]
        key = (id(dec), action, round(stop_pct, 6), round(target_pct, 6), len(bars))
        if key not in memo:
            px, buy = dec["price"], action == "BUY"
            g = grade_one({"action": action, "entry": px,
                           "stop": px * (1 - stop_pct) if buy else px * (1 + stop_pct),
                           "target": px * (1 + target_pct) if buy else px * (1 - target_pct)}, bars)
            net = g["move_pct"] - 2 * COST_BPS[dec["sleeve"]] / 100
            memo[key] = {"status": g["status"], "gross_pct": g["move_pct"], "net_pct": round(net, 4)}
        trades.append({"symbol": dec["symbol"], "day": dec["day"], "hour": dec["t"].strftime("%H:%M"),
                       "action": action, **memo[key]})
        busy[dec["symbol"]] = dec["t"] + timedelta(minutes=5 * len(bars))
    return trades


def run(symbols: list[str] | None = None, log=print) -> dict[str, Any]:
    started = time.time()
    if symbols is None:
        from india_intraday_calls import session_watchlist

        symbols = session_watchlist()
    symbols = sorted({s.upper() for s in symbols})
    log(f"India tuning: replaying {len(symbols)} NSE stocks over the last {REPLAY_DAYS} days…")
    decisions = sorted(build_decisions(symbols, log=log), key=lambda d: (d["symbol"], d["t"]))
    wf = walk_forward(decisions, GRID, tuning.current("in"), simulate)
    report = {
        "market": "in",
        "label": "India (NSE)",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generated_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "symbols": symbols,
        "decision_points": len(decisions),
        "cost_bps_per_side": COST_BPS,
        "graded_on": "5-minute bars",
        **wf,
        "approved": tuning.approved_info("in"),
        "seconds": round(time.time() - started, 1),
    }
    write_json_atomic(REPORT_FILE, report)
    log(f"India tuning report written in {report['seconds']}s: {wf['verdict']['reason']}")
    return report


def last_report() -> dict[str, Any] | None:
    import json

    try:
        return json.loads(REPORT_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


if __name__ == "__main__":
    r = run()
    for name in ("current", "suggested"):
        block = r.get(name)
        if block:
            print(f"{name:9} {block['params']}\n          train {block['train']}\n          test  {block['test']}")
    print("verdict:", r["verdict"])
