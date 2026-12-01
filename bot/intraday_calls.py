"""
Intraday day-trade calls (paper research mode).

Designed for same-session trading:
  - Primary decision: 5-minute bars
  - Confirmation: 1-minute bars (blocks conflicting entries)
  - Outputs: ACTION, entry, stop-loss, take-profit
  - Tighter risk than swing mode (default 0.8% SL / 1.5% TP)

Usage:
  python intraday_calls.py
  python intraday_calls.py AAPL TSLA GOOGL
  python intraday_calls.py --loop 5

LOG ONLY by default. This script does not place orders.
"""

from __future__ import annotations

import argparse
import csv
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

import nyse_calendar
import tuning
from indicators import evaluate_all
from market_data import fetch_intraday_bars
from signal_engine import combine_labels

# ---------------------------------------------------------------------------
# Intraday tunables
# ---------------------------------------------------------------------------

# Slightly more sensitive than swing (daily) mode so intraday setups can fire
INTRADAY_BUY_THRESHOLD = 1.0
INTRADAY_SELL_THRESHOLD = -1.0

# Paper fills 17 Aug IST: AAPL +$0.40/sh (~0.13%), AVGO +$1.00/sh (~0.25%).
# Aim first target near that, still scaled by 30m ATR (AVGO keeps a bigger $ target).
STOP_ATR_MULT = 0.80
TARGET_ATR_MULT = 0.70
MIN_STOP_PCT = 0.0012   # 0.12%
MAX_STOP_PCT = 0.0040   # 0.40%
MIN_TARGET_PCT = 0.0013 # 0.13%  (AAPL realized)
MAX_TARGET_PCT = 0.0040 # 0.40%  (cap so we do not stretch back to 0.7%)
# NVDA 21 Aug: user hit stop on a Sell (prior NVDA note was a small win).
# Weak -1/-1 shorts + 0.40% cap get shaken out on NVDA-like names.
WHIPPY_SYMBOLS = {"NVDA", "AMD", "TSLA", "META", "SMCI", "AVGO", "TCS", "LT", "MARUTI"}
STRONG_SELL_SCORE = -2.0
STRONG_BUY_SCORE = 2.0
WHIPPY_MAX_STOP_PCT = 0.0065  # 0.65% — TCS noise sat inside the old 0.40% box
WHIPPY_MAX_TARGET_PCT = 0.0055
# Fallback if ATR cannot be computed
STOP_LOSS_PCT = 0.0025
TAKE_PROFIT_PCT = 0.0035
# Stay in the call this long before reversing (unless SL/TP hits)
HOLD_MINUTES = 30
FLATTEN_MINUTES = 20

DEFAULT_WATCHLIST = ["AAPL", "TSLA", "GOOGL", "MSFT", "NVDA", "AMZN", "META", "SPY"]

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
CALL_LOG = OUTPUT_DIR / "intraday_calls.csv"
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")


def is_regular_market_hours() -> bool:
    """NYSE regular session, with holidays and 1 p.m. early closes (nyse_calendar.py)."""
    return nyse_calendar.is_open()


def minutes_to_close() -> int:
    return nyse_calendar.minutes_to_close()


def score_frame(df: pd.DataFrame, p: dict[str, Any] | None = None) -> dict[str, Any]:
    """Score using indicator labels, with intraday thresholds.

    p: tuned US settings (tuning.py); None keeps the original thresholds (the NSE board).
    """
    results = evaluate_all(df)
    # Temporarily reuse combiner math, then re-threshold for intraday
    combined = combine_labels(results)
    score = float(combined["score"])
    buy_th, sell_th = INTRADAY_BUY_THRESHOLD, INTRADAY_SELL_THRESHOLD
    if p:
        buy_th, sell_th = p["threshold"], -p["threshold"]
        if p.get("drop"):
            score -= sum(c["points"] for c in combined["contributions"] if c["indicator"] == p["drop"])
            combined["score"] = round(score, 2)
    if score >= buy_th:
        signal = "BUY"
    elif score <= sell_th:
        signal = "SELL"
    else:
        signal = "HOLD"
    combined["signal"] = signal
    combined["buy_threshold"] = buy_th
    combined["sell_threshold"] = sell_th
    combined["indicators"] = results
    return combined


def decide_call(primary: dict[str, Any], confirm: dict[str, Any]) -> tuple[str, str]:
    """
    Early-entry / early-out on 30m primary, 5m confirm:
      - BUY: 30m BUY, 5m not opposite
      - SELL: both 30m and 5m SELL (confirmed short)
      - EXIT: 30m SELL but 5m not SELL — flatten longs only
    """
    p, c = primary["signal"], confirm["signal"]
    if p == "BUY" and c == "SELL":
        return "HOLD", "blocked: 30m BUY vs 5m SELL"
    if p == "SELL" and c == "BUY":
        return "HOLD", "blocked: 30m SELL vs 5m BUY"
    if p == "HOLD":
        return "HOLD", "5m not decisive"
    if p == "BUY" and c == "BUY":
        return "BUY", "BUY confirmed: 30m+5m"
    if p == "BUY":
        return "HOLD", "blocked: 30m BUY needs 5m BUY"
    if p == "SELL" and c == "SELL":
        return "SELL", "SELL confirmed: 30m+5m (short)"
    if p == "SELL":
        return "EXIT", "EXIT longs only: 30m SELL, 5m not confirmed"
    return "HOLD", "no setup"


def median_bar_range(df: pd.DataFrame, bars: int = 20) -> float:
    window = df.tail(max(bars, 5))
    return float((window["high"] - window["low"]).median())


def atr_value(df: pd.DataFrame, length: int = 14) -> float:
    high = df["high"]
    low = df["low"]
    close = df["close"]
    prev = close.shift(1)
    tr = pd.concat(
        [(high - low).abs(), (high - prev).abs(), (low - prev).abs()],
        axis=1,
    ).max(axis=1)
    atr = float(tr.tail(length).mean())
    typical = median_bar_range(df)
    return max(atr, typical * 0.6, 0.0)


def clip_pct(value: float, lo: float, hi: float) -> float:
    return min(max(value, lo), hi)


def sl_tp_pct(price: float, atr: float, symbol: str = "") -> tuple[float, float]:
    """Stop/target as fractions of price, scaled to 30m movement."""
    if price <= 0 or atr <= 0:
        return STOP_LOSS_PCT, TAKE_PROFIT_PCT
    whippy = str(symbol).upper() in WHIPPY_SYMBOLS
    max_stop = WHIPPY_MAX_STOP_PCT if whippy else MAX_STOP_PCT
    max_tgt = WHIPPY_MAX_TARGET_PCT if whippy else MAX_TARGET_PCT
    stop_pct = clip_pct(STOP_ATR_MULT * atr / price, MIN_STOP_PCT, max_stop)
    target_pct = clip_pct(TARGET_ATR_MULT * atr / price, MIN_TARGET_PCT, max_tgt)
    if target_pct < stop_pct * 1.1:
        target_pct = clip_pct(stop_pct * 1.15, MIN_TARGET_PCT, max_tgt)
    return stop_pct, target_pct


def trade_plan(action: str, price: float, stop_pct: float, target_pct: float) -> dict[str, float | str]:
    px = round(price, 2)
    if action == "BUY":
        return {
            "side": "BUY",
            "entry": px,
            "stop": round(price * (1 - stop_pct), 2),
            "target": round(price * (1 + target_pct), 2),
        }
    if action == "SELL":
        return {
            "side": "SELL",
            "entry": px,
            "stop": round(price * (1 + stop_pct), 2),
            "target": round(price * (1 - target_pct), 2),
        }
    if action == "EXIT":
        return {"side": "FLATTEN_LONG", "entry": px, "stop": "-", "target": "-"}
    return {"side": "-", "entry": px, "stop": "-", "target": "-"}


def analyze_symbol(symbol: str) -> dict[str, Any]:
    df30 = fetch_intraday_bars(symbol, minutes=30, lookback_days=15, min_bars=40)
    df5 = fetch_intraday_bars(symbol, minutes=5, lookback_days=10, min_bars=40)
    price = float(df30["close"].iloc[-1])

    p = tuning.current()  # approved settings from the daily tuning report, else the originals
    primary = score_frame(df30, p)
    confirm = score_frame(df5, p)
    action, note = decide_call(primary, confirm)
    if symbol.upper() in WHIPPY_SYMBOLS:
        if action == "SELL" and (
            float(primary["score"]) > STRONG_SELL_SCORE or float(confirm["score"]) > STRONG_SELL_SCORE
        ):
            action = "HOLD"
            note = (
                f"blocked weak short {symbol.upper()}: need 30m and 5m score "
                f"<= {STRONG_SELL_SCORE:g}"
            )
        elif action == "BUY" and (
            float(primary["score"]) < STRONG_BUY_SCORE or float(confirm["score"]) < STRONG_BUY_SCORE
        ):
            action = "HOLD"
            note = (
                f"blocked weak long {symbol.upper()}: need 30m and 5m score "
                f">= {STRONG_BUY_SCORE:g}"
            )
    if (p["direction"] == "long" and action == "SELL") or (p["direction"] == "short" and action == "BUY"):
        note = f"tuned: {p['direction']} calls only"
        action = "HOLD"
    now_ny = datetime.now(ET)
    if p["skip_open"] and action in ("BUY", "SELL") and (now_ny.hour, now_ny.minute) < (10, 30):
        note = "tuned: no new calls before 10:30 New York"
        action = "HOLD"
    atr = atr_value(df30)
    stop_pct, target_pct = tuning.sl_tp(price, atr, symbol, p)
    plan = trade_plan(action, price, stop_pct, target_pct)

    mtc = minutes_to_close()
    if is_regular_market_hours() and mtc <= FLATTEN_MINUTES and action in ("BUY", "SELL"):
        action = "EXIT" if action == "SELL" else "HOLD"
        if action == "EXIT":
            note = f"flatten window {mtc}m to close — no new sells; cover/exit"
        else:
            note = f"no new buys - {mtc}m to close (flatten window)"
        plan = trade_plan(action, price, stop_pct, target_pct)

    wait_min = 0 if action in ("HOLD", "EXIT") else min(HOLD_MINUTES, max(mtc, 0) if is_regular_market_hours() else HOLD_MINUTES)
    if action in ("BUY", "SELL") and wait_min < 5:
        wait_min = max(wait_min, 0)
    wait_until_dt = datetime.now(IST) + timedelta(minutes=wait_min) if wait_min else None
    wait_until = wait_until_dt.strftime("%H:%M IST") if wait_until_dt else "-"
    wait_until_iso = wait_until_dt.isoformat() if wait_until_dt else ""

    return {
        "symbol": symbol,
        "price": round(price, 2),
        "action": action,
        "confidence": note,
        "score_5m": confirm["score"],
        "signal_5m": confirm["signal"],
        "score_1m": primary["score"],
        "signal_1m": primary["signal"],
        "score_30m": primary["score"],
        "signal_30m": primary["signal"],
        "side": plan["side"],
        "entry": plan["entry"],
        "stop": plan["stop"],
        "target": plan["target"],
        "wait_min": wait_min,
        "wait_until": wait_until,
        "wait_until_iso": wait_until_iso,
        "atr": round(atr, 4),
        "stop_pct": round(stop_pct * 100, 3),
        "target_pct": round(target_pct * 100, 3),
        "reasoning_5m": primary["reasoning"],
    }


def log_calls(rows: list[dict[str, Any]]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fields = [
        "timestamp_utc",
        "symbol",
        "price",
        "action",
        "confidence",
        "score_5m",
        "signal_5m",
        "score_1m",
        "signal_1m",
        "side",
        "entry",
        "stop",
        "target",
        "wait_min",
        "wait_until",
    ]
    write_header = not CALL_LOG.exists()
    with CALL_LOG.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if write_header:
            w.writeheader()
        ts = datetime.now(timezone.utc).isoformat()
        for r in rows:
            w.writerow(
                {
                    "timestamp_utc": ts,
                    "symbol": r["symbol"],
                    "price": r["price"],
                    "action": r["action"],
                    "confidence": r["confidence"],
                    "score_5m": r["score_5m"],
                    "signal_5m": r["signal_5m"],
                    "score_1m": r["score_1m"],
                    "signal_1m": r["signal_1m"],
                    "side": r["side"],
                    "entry": r["entry"],
                    "stop": r["stop"],
                    "target": r["target"],
                    "wait_min": r.get("wait_min", HOLD_MINUTES),
                    "wait_until": r.get("wait_until", "-"),
                }
            )


def print_calls(rows: list[dict[str, Any]]) -> None:
    now = datetime.now(IST)
    print("=" * 72)
    print("INTRADAY CALLS (paper research) - not financial advice")
    print(f"Time IST: {now.strftime('%Y-%m-%d %H:%M IST')} | market_open={is_regular_market_hours()}")
    if is_regular_market_hours():
        print(
            f"Minutes to close: {minutes_to_close()} | "
            f"no new buys/sells inside {FLATTEN_MINUTES}m of close"
        )
    print(
        f"Rules: 30m+5m both agree | hold {HOLD_MINUTES}m | "
        f"SL/TP from 30m ATR (not a fixed 0.7% target)"
    )
    print("=" * 72)

    table = pd.DataFrame(
        [
            {
                "symbol": r["symbol"],
                "price": r["price"],
                "tv": r["action"] if r["action"] in ("BUY", "SELL", "EXIT") else "-",
                "action": r["action"],
                "30m": f"{r.get('signal_30m', r.get('signal_1m', ''))}({r.get('score_30m', r.get('score_1m', 0)):+.0f})",
                "5m": f"{r['signal_5m']}({r['score_5m']:+.0f})",
                "entry": r["entry"],
                "stop": r["stop"],
                "target": r["target"],
                "wait": f"{r.get('wait_min', 0)}m until {r.get('wait_until', '-')}",
                "note": r["confidence"],
            }
            for r in rows
        ]
    )
    print(table.to_string(index=False))
    print()
    actionable = [r for r in rows if r["action"] in ("BUY", "SELL", "EXIT")]
    if not actionable:
        print("No actionable day-trade entries right now (all HOLD).")
    else:
        print("Actionable (TradingView paper):")
        for r in actionable:
            if r["action"] == "BUY":
                how = "BUY  (Buy, SL below, TP above)"
            elif r["action"] == "SELL":
                how = "SELL (Sell/short, SL above, TP below)"
            else:
                how = "EXIT (close long; do not open short)"
            print(
                f"  {how:40} {r['symbol']:5} @ {r['entry']} | "
                f"stop {r['stop']} ({r.get('stop_pct', '?')}%) | "
                f"target {r['target']} ({r.get('target_pct', '?')}%) | "
                f"wait {r.get('wait_min', HOLD_MINUTES)}m (don't reverse before {r.get('wait_until', '-')})"
            )
    print(f"\nLogged -> {CALL_LOG}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Intraday day-trade calls")
    p.add_argument("symbols", nargs="*", help="Tickers (default watchlist)")
    p.add_argument("--loop", type=int, default=0, help="Repeat every N minutes (0=once)")
    p.add_argument("--cycles", type=int, default=0, help="Stop after N loops (0=forever)")
    return p.parse_args()


def run_once(symbols: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for sym in symbols:
        try:
            rows.append(analyze_symbol(sym))
            print(f"  scanned {sym}")
        except Exception as exc:  # noqa: BLE001
            print(f"  skip {sym}: {exc}")
    if rows:
        log_calls(rows)
        print_calls(rows)
    return rows


def main() -> None:
    args = parse_args()
    symbols = [s.upper() for s in args.symbols] or DEFAULT_WATCHLIST
    print("Building intraday calls...")
    if args.loop <= 0:
        run_once(symbols)
        return

    cycle = 0
    while True:
        cycle += 1
        print(f"\n----- Call cycle {cycle} -----")
        run_once(symbols)
        if args.cycles and cycle >= args.cycles:
            break
        print(f"Sleeping {args.loop} minute(s)...")
        time.sleep(args.loop * 60)


if __name__ == "__main__":
    main()
