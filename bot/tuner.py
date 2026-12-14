"""
Daily tuning report for the US board: which settings would have made the
bot's 30-minute calls pay, judged on days the settings were NOT tuned on.

  python tuner.py            # build output/tuning_report.json (a few minutes)

How it works
  1. Replay: for the last ~3 weeks, at every half hour of the regular session
     (as the live bot scans), recompute the 30-minute and 5-minute indicator
     labels exactly like intraday_calls.analyze_symbol, using only bars that
     had finished by then.
  2. Grade: each BUY / SELL is played out on the 1-minute bars of the next
     30 minutes with call_scorecard.grade_one (target first, stop first, or
     the 30-minute close), minus COST_BPS_PER_SIDE on entry and exit. One
     trade per stock at a time, like the board.
  3. Walk forward: every combination in GRID is scored on the older days
     (train); the best one by average net profit per trade is then checked on
     the newest days (test), next to the settings the bot uses now.
  4. Verdict: a change is suggested only if it beats the current settings on
     the test days, earns more than costs there, and has enough trades.
     Nothing changes in the live bot until you approve it (tuning.py).

The goal is profit after costs, not win rate: many small wins and a few big
losses can show a high win rate and still lose money.
"""

from __future__ import annotations

import itertools
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

import nyse_calendar
import tuning
from call_scorecard import grade_one
from intraday_calls import STRONG_BUY_SCORE, STRONG_SELL_SCORE, WHIPPY_SYMBOLS, decide_call
from json_store import write_json_atomic

OUTPUT = Path(__file__).resolve().parent / "output"
REPORT_FILE = OUTPUT / "tuning_report.json"
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

REPLAY_DAYS = 21            # calendar days of decisions to replay
WARMUP_DAYS = 30            # extra history so the indicators have enough bars
WINDOW_MIN = 30
COST_BPS_PER_SIDE = 2.0     # 0.02% per side: spread + slippage on liquid US stocks
TEST_SHARE = 0.3            # newest 30% of days are kept for the test
MIN_TRAIN_TRADES = 30
MIN_TEST_TRADES = 20
MIN_EDGE_PCT = 0.01         # must beat current settings by 0.01% per trade on the test days

GRID: dict[str, list[Any]] = {
    "threshold": [1.0, 2.0, 3.0],
    "direction": ["both", "long", "short"],
    "stop_atr": [0.6, 0.8, 1.2],
    "target_atr": [0.7, 1.0, 1.5],
    "max_target_pct": [0.004, 0.008],
    "skip_open": [False, True],
    "drop": [None, "EMA crossover", "RSI(14)", "MACD", "Bollinger Bands(20,2)", "Volume vs 20d avg"],
}


# ---------- data ----------

def _bars(symbol: str, minutes: int, start: datetime, end: datetime) -> pd.DataFrame:
    """All IEX bars between start and end (alpaca-py pages through them when no limit is set)."""
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    from market_data import _normalize_bars, load_keys

    key, secret = load_keys()
    client = StockHistoricalDataClient(key, secret)
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame(minutes, TimeFrameUnit.Minute),
                           start=start, end=end, feed=DataFeed.IEX)
    df = client.get_stock_bars(req).df
    if df.empty:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
    return _normalize_bars(df, symbol)


def decision_times(day: datetime.date) -> list[datetime]:
    """Half-hour marks from 10:00 New York to 20 minutes before the close (the flatten window)."""
    hours = nyse_calendar.session(day)
    if not hours:
        return []
    close = datetime.combine(day, hours[1], ET)
    t = datetime.combine(day, datetime.min.time(), ET).replace(hour=10)
    out = []
    while t <= close - timedelta(minutes=20):
        out.append(t)
        t += timedelta(minutes=30)
    return out


# ---------- replay ----------

def _labels(results: list[dict[str, Any]]) -> dict[str, int]:
    return {r["name"]: {"bullish": 1, "bearish": -1}.get(r["label"], 0) for r in results}


def build_decisions(symbols: list[str], now: datetime | None = None, log=print) -> list[dict[str, Any]]:
    """Indicator labels, ATR, price and the next 30 minutes of 1-minute bars at every replayed half hour."""
    from indicators import evaluate_all
    from intraday_calls import atr_value

    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=REPLAY_DAYS)
    decisions: list[dict[str, Any]] = []
    for sym in symbols:
        try:
            df30 = _bars(sym, 30, start - timedelta(days=WARMUP_DAYS), now)
            df5 = _bars(sym, 5, start - timedelta(days=7), now)
            df1 = _bars(sym, 1, start, now)
        except Exception as exc:  # noqa: BLE001
            log(f"  {sym}: no data ({exc})")
            continue
        if df30.empty or df5.empty or df1.empty:
            log(f"  {sym}: no data")
            continue
        end30 = df30["date"] + pd.Timedelta(minutes=30)
        end5 = df5["date"] + pd.Timedelta(minutes=5)
        end1 = df1["date"] + pd.Timedelta(minutes=1)
        days = sorted({d.astimezone(ET).date() for d in df1["date"]})
        n = 0
        for day in days:
            for t_et in decision_times(day):
                t = pd.Timestamp(t_et.astimezone(timezone.utc))
                if t + pd.Timedelta(minutes=WINDOW_MIN) > pd.Timestamp(now):
                    continue
                s30 = df30[end30 <= t].tail(200)
                s5 = df5[end5 <= t].tail(300)
                before = df1[end1 <= t]
                path = df1[(df1["date"] >= t) & (df1["date"] < t + pd.Timedelta(minutes=WINDOW_MIN))]
                if len(s30) < 40 or len(s5) < 40 or before.empty or path.empty:
                    continue
                decisions.append({
                    "symbol": sym,
                    "t": t_et,
                    "day": day.isoformat(),
                    "price": float(before["close"].iloc[-1]),
                    "atr": atr_value(s30),
                    "l30": _labels(evaluate_all(s30)),
                    "l5": _labels(evaluate_all(s5)),
                    "path": [{"high": float(h), "low": float(lo), "close": float(c)}
                             for h, lo, c in zip(path["high"], path["low"], path["close"])],
                })
                n += 1
        log(f"  {sym}: {n} decision points")
    return decisions


# ---------- the same rules as intraday_calls.analyze_symbol, driven by params ----------

def _signal(score: float, threshold: float) -> str:
    return "BUY" if score >= threshold else "SELL" if score <= -threshold else "HOLD"


def action_for(dec: dict[str, Any], p: dict[str, Any]) -> str:
    s30 = sum(v for k, v in dec["l30"].items() if k != p["drop"])
    s5 = sum(v for k, v in dec["l5"].items() if k != p["drop"])
    action, _ = decide_call({"signal": _signal(s30, p["threshold"])}, {"signal": _signal(s5, p["threshold"])})
    if dec["symbol"] in WHIPPY_SYMBOLS:
        if action == "SELL" and (s30 > STRONG_SELL_SCORE or s5 > STRONG_SELL_SCORE):
            action = "HOLD"
        elif action == "BUY" and (s30 < STRONG_BUY_SCORE or s5 < STRONG_BUY_SCORE):
            action = "HOLD"
    if action not in ("BUY", "SELL"):
        return "HOLD"
    if (p["direction"] == "long" and action == "SELL") or (p["direction"] == "short" and action == "BUY"):
        return "HOLD"
    if p["skip_open"] and dec["t"].hour == 10 and dec["t"].minute == 0:
        return "HOLD"
    return action


def stop_target(dec: dict[str, Any], p: dict[str, Any]) -> tuple[float, float]:
    return tuning.sl_tp(dec["price"], dec["atr"], dec["symbol"], p)


def _outcome(dec: dict[str, Any], action: str, stop_pct: float, target_pct: float, memo: dict) -> dict[str, Any]:
    key = (id(dec), action, round(stop_pct, 6), round(target_pct, 6))
    if key not in memo:
        px = dec["price"]
        buy = action == "BUY"
        call = {"action": action, "entry": px,
                "stop": px * (1 - stop_pct) if buy else px * (1 + stop_pct),
                "target": px * (1 + target_pct) if buy else px * (1 - target_pct)}
        g = grade_one(call, dec["path"])
        net = g["move_pct"] - 2 * COST_BPS_PER_SIDE / 100
        memo[key] = {"status": g["status"], "gross_pct": g["move_pct"], "net_pct": round(net, 4)}
    return memo[key]


def simulate(decisions: list[dict[str, Any]], p: dict[str, Any], memo: dict) -> list[dict[str, Any]]:
    """Trades these settings would have made, one per stock at a time."""
    trades = []
    busy: dict[str, datetime] = {}
    for dec in decisions:
        if busy.get(dec["symbol"]) and dec["t"] < busy[dec["symbol"]]:
            continue
        action = action_for(dec, p)
        if action == "HOLD":
            continue
        stop_pct, target_pct = stop_target(dec, p)
        out = _outcome(dec, action, stop_pct, target_pct, memo)
        trades.append({"symbol": dec["symbol"], "day": dec["day"], "hour": dec["t"].strftime("%H:%M"),
                       "action": action, **out})
        busy[dec["symbol"]] = dec["t"] + timedelta(minutes=WINDOW_MIN)
    return trades


def stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if not n:
        return {"trades": 0, "win_rate": None, "avg_net_pct": None, "total_net_pct": 0.0, "profit_factor": None,
                "targets": 0, "stops": 0}
    nets = [t["net_pct"] for t in trades]
    gains, losses = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
    return {
        "trades": n,
        "win_rate": round(100 * sum(1 for x in nets if x > 0) / n, 1),
        "avg_net_pct": round(sum(nets) / n, 4),
        "total_net_pct": round(sum(nets), 3),
        "profit_factor": round(gains / losses, 2) if losses else None,
        "targets": sum(1 for t in trades if t["status"] == "target"),
        "stops": sum(1 for t in trades if t["status"] == "stop"),
    }


def _grouped(trades: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list] = defaultdict(list)
    for t in trades:
        groups[t[key]].append(t)
    return {k: stats(v) for k, v in sorted(groups.items())}


# ---------- the report ----------

def walk_forward(decisions: list[dict[str, Any]], grid: dict[str, list[Any]], current: dict[str, Any],
                 simulate_fn, test_share: float = TEST_SHARE, min_days: int = 5) -> dict[str, Any]:
    """Pick the best grid setting on the older days, judge it next to the current one on the newest days."""
    days = sorted({d["day"] for d in decisions})
    if len(days) < min_days:
        raise RuntimeError(f"only {len(days)} trading days of data; need at least {min_days}")
    n_test = max(2, round(len(days) * test_share))
    train_days, test_days = set(days[:-n_test]), set(days[-n_test:])
    train = [d for d in decisions if d["day"] in train_days]
    test = [d for d in decisions if d["day"] in test_days]

    memo: dict = {}
    keys = list(grid)
    best, best_key = None, None
    tried = 0
    for values in itertools.product(*(grid[k] for k in keys)):
        p = {**current, **dict(zip(keys, values))}
        s = stats(simulate_fn(train, p, memo))
        tried += 1
        if s["trades"] < MIN_TRAIN_TRADES:
            continue
        rank = (s["avg_net_pct"], s["profit_factor"] or 0)
        if best_key is None or rank > best_key:
            best, best_key = p, rank

    cur_test = stats(simulate_fn(test, current, memo))
    result: dict[str, Any] = {"params": current, "train": stats(simulate_fn(train, current, memo)), "test": cur_test}
    suggestion = None
    if best:
        suggestion = {"params": best, "train": stats(simulate_fn(train, best, memo)), "test": stats(simulate_fn(test, best, memo))}

    verdict = {"adopt": False, "reason": ""}
    if not suggestion:
        verdict["reason"] = f"No setting made {MIN_TRAIN_TRADES}+ trades on the training days."
    elif suggestion["params"] == current:
        verdict["reason"] = "The current settings were already the best on the training days."
    else:
        st, ct = suggestion["test"], cur_test
        if st["trades"] < MIN_TEST_TRADES:
            verdict["reason"] = f"Only {st['trades']} test trades; need {MIN_TEST_TRADES}+ before trusting it."
        elif st["avg_net_pct"] is None or st["avg_net_pct"] <= 0:
            verdict["reason"] = "Even the best setting lost money after costs on the test days."
        elif ct["avg_net_pct"] is not None and st["avg_net_pct"] < ct["avg_net_pct"] + MIN_EDGE_PCT:
            verdict["reason"] = "It did not beat the current settings by enough on the test days."
        else:
            verdict = {"adopt": True,
                       "reason": "Beat the current settings on days it was not tuned on, and earned more than costs."}

    all_current = simulate_fn(decisions, current, memo)
    return {
        "train_days": sorted(train_days),
        "test_days": sorted(test_days),
        "combinations_tried": tried,
        "current": result,
        "suggested": suggestion,
        "verdict": verdict,
        "current_by_symbol": _grouped(all_current, "symbol"),
        "current_by_hour": _grouped(all_current, "hour"),
    }


def run(symbols: list[str] | None = None, log=print) -> dict[str, Any]:
    started = time.time()
    if symbols is None:
        import dashboard

        symbols, _ = dashboard.load_watchlist()
    symbols = sorted({s.upper() for s in symbols})
    log(f"Tuning: replaying {len(symbols)} stocks over the last {REPLAY_DAYS} days…")
    decisions = sorted(build_decisions(symbols, log=log), key=lambda d: (d["symbol"], d["t"]))
    wf = walk_forward(decisions, GRID, tuning.current("us"), simulate)
    report = {
        "market": "us",
        "label": "US",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generated_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "symbols": symbols,
        "decision_points": len(decisions),
        "cost_bps_per_side": COST_BPS_PER_SIDE,
        **wf,
        "approved": tuning.approved_info("us"),
        "seconds": round(time.time() - started, 1),
    }
    write_json_atomic(REPORT_FILE, report)
    log(f"Tuning report written in {report['seconds']}s: {wf['verdict']['reason']}")
    return report


def last_report() -> dict[str, Any] | None:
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
