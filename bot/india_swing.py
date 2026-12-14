"""
India daily swing strategy: multi-day, long-only trades on Nifty 50 large caps.

Why: the 30-minute NSE board cannot beat its costs (14 Dec 2026 sweep: about
+0.03% gross per trade against a 0.16% round trip). Daily swings move 1-3%, so
costs are a small share of each trade.

Rules (decided on daily bars, filled at the decision bar's close):
  pullback   close above its 200-day average (if trend_filter) and RSI(2) below
             rsi_entry -> BUY. Exit when the close is back above its 5-day average.
  breakout   close at a new `channel`-day high (above the 200-day average if
             trend_filter) -> BUY. Exit when the close falls below the
             channel/2-day low.
  Both:      optional stop (stop_atr x ATR(14) under the entry, checked on each
             day's low, gaps fill at the open), optional target (target_atr x ATR,
             checked on the high; a day touching both counts as the stop), and a
             max_hold in trading days, after which the trade closes at the close.
Costs: 0.15% a side (STT, stamp, exchange, GST, slippage on delivery trades).

  python india_swing.py backtest     # walk-forward report -> output/india_swing_report.json

Read-only market data (Yahoo .NS daily bars). Paper money only: never places orders.
"""

from __future__ import annotations

import itertools
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from json_store import write_json_atomic

OUTPUT = Path(__file__).resolve().parent / "output"
REPORT_FILE = OUTPUT / "india_swing_report.json"
SETTINGS_FILE = OUTPUT / "india_swing_settings.json"
BOOK_FILE = OUTPUT / "india_swing_paper.json"

COST_PER_SIDE = 0.0015
STARTING_CASH = 1_000_000.0
MAX_POSITIONS = 10
YEARS = 5
TEST_SHARE = 0.3
MIN_TRAIN_TRADES = 60
MIN_TEST_TRADES = 30

# Nifty 50 names with clean Yahoo .NS daily history (today's members: the backtest has
# survivorship bias, as names that left the index are missing).
UNIVERSE = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "BHARTIARTL", "ITC", "SBIN", "LT",
    "HINDUNILVR", "BAJFINANCE", "KOTAKBANK", "AXISBANK", "MARUTI", "SUNPHARMA", "HCLTECH",
    "TITAN", "ULTRACEMCO", "ASIANPAINT", "NTPC", "POWERGRID", "M&M", "TATASTEEL", "WIPRO",
    "NESTLEIND", "ONGC", "JSWSTEEL", "ADANIPORTS", "COALINDIA", "BAJAJFINSV", "TECHM",
    "GRASIM", "HINDALCO", "CIPLA", "DRREDDY", "EICHERMOT", "BRITANNIA", "HEROMOTOCO",
    "APOLLOHOSP", "TRENT", "BEL", "SHRIRAMFIN",
]
BENCHMARK = "^NSEI"

DEFAULTS: dict[str, Any] = {
    "family": "pullback", "rsi_entry": 10, "channel": 55, "trend_filter": True,
    "stop_atr": 3.0, "target_atr": None, "max_hold": 10, "market_filter": False,
}
GRID: dict[str, list[Any]] = {
    "family": ["pullback", "breakout"],
    "rsi_entry": [5, 10, 20],      # pullback only
    "channel": [20, 55],           # breakout only
    "trend_filter": [True, False],
    "stop_atr": [2.0, 3.0, None],
    "target_atr": [3.0, None],
    "max_hold": [5, 10, 20],
    "market_filter": [True, False],  # buy only while the Nifty closes above its 200-day average
}


# --------------------------------------------------------------------------- data

def fetch_daily(symbol: str, years: int = YEARS) -> pd.DataFrame:
    import yfinance as yf

    ysym = symbol if symbol.startswith("^") or symbol.endswith(".NS") else f"{symbol}.NS"
    df = yf.Ticker(ysym).history(period=f"{years}y", interval="1d", auto_adjust=True)
    if df.empty:
        raise RuntimeError(f"no daily bars for {ysym}")
    df = df.reset_index().rename(columns={"Date": "date", "Open": "open", "High": "high",
                                          "Low": "low", "Close": "close", "Volume": "volume"})
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
    return add_indicators(df[["date", "open", "high", "low", "close", "volume"]].reset_index(drop=True))


def _rsi(close: pd.Series, n: int) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100)


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    c = df["close"]
    df["sma5"] = c.rolling(5).mean()
    df["sma200"] = c.rolling(200).mean()
    df["rsi2"] = _rsi(c, 2)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - c.shift()).abs(), (df["low"] - c.shift()).abs()], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()
    for n in (20, 55):
        df[f"hi{n}"] = df["high"].rolling(n).max()
        df[f"lo{n // 2}"] = df["low"].rolling(n // 2).min()
    return df


# --------------------------------------------------------------------------- rules

def entry_signal(row, p: dict[str, Any]) -> float | None:
    """A rank score (higher = stronger) when the day's close is a BUY under p, else None."""
    if any(pd.isna(row.get(k)) for k in ("sma200", "atr", "rsi2")):
        return None
    if p["trend_filter"] and row["close"] <= row["sma200"]:
        return None
    if p.get("market_filter") and not row.get("mkt_ok", True):
        return None
    if p["family"] == "pullback":
        return (p["rsi_entry"] - row["rsi2"]) if row["rsi2"] < p["rsi_entry"] else None
    n = int(p["channel"])
    hi = row.get(f"hi{n}")
    return (row["close"] / row["sma200"]) if hi is not None and not pd.isna(hi) and row["high"] >= hi and row["close"] >= hi * 0.995 else None


def exit_check(row, pos: dict[str, Any], p: dict[str, Any], days_held: int) -> tuple[str, float] | None:
    """(reason, fill price) when the position closes on this day's bar, else None."""
    stop, target = pos.get("stop"), pos.get("target")
    if stop is not None and row["low"] <= stop:
        return "STOP", min(stop, row["open"])
    if target is not None and row["high"] >= target:
        return "TARGET", max(target, row["open"])
    if p["family"] == "pullback":
        if not pd.isna(row["sma5"]) and row["close"] > row["sma5"]:
            return "RULE", float(row["close"])
    else:
        lo = row.get(f"lo{int(p['channel']) // 2}")
        if lo is not None and not pd.isna(lo) and row["close"] < pos["channel_low"]:
            return "RULE", float(row["close"])
    if days_held >= int(p["max_hold"]):
        return "TIME", float(row["close"])
    return None


def open_levels(row, p: dict[str, Any]) -> dict[str, Any]:
    px, atr = float(row["close"]), float(row["atr"])
    lo = row.get(f"lo{int(p['channel']) // 2}")
    return {
        "entry": px,
        "stop": round(px - p["stop_atr"] * atr, 2) if p.get("stop_atr") else None,
        "target": round(px + p["target_atr"] * atr, 2) if p.get("target_atr") else None,
        "channel_low": float(lo) if lo is not None and not pd.isna(lo) else 0.0,
    }


# --------------------------------------------------------------------------- backtest

def trades_for(df: pd.DataFrame, symbol: str, p: dict[str, Any]) -> list[dict[str, Any]]:
    """Every trade for one stock (one at a time), each with its net % after costs."""
    out, pos, entry_i = [], None, 0
    rows = df.to_dict("records")
    for i, row in enumerate(rows):
        r = row
        if pos is not None:
            if p["family"] == "breakout" and i > 0:  # the exit channel trails up, never down
                prev = rows[i - 1].get(f"lo{int(p['channel']) // 2}")
                if prev is not None and not pd.isna(prev):
                    pos["channel_low"] = max(pos["channel_low"], float(prev))
            hit = exit_check(r, pos, p, i - entry_i)
            if hit:
                reason, px = hit
                gross = px / pos["entry"] - 1
                out.append({"symbol": symbol, "entry_date": rows[entry_i]["date"], "exit_date": row["date"],
                            "days": i - entry_i, "reason": reason, "gross_pct": 100 * gross,
                            "net_pct": 100 * (gross - 2 * COST_PER_SIDE), "score": pos["score"]})
                pos = None
            continue
        score = entry_signal(r, p)
        if score is not None:
            pos, entry_i = {**open_levels(r, p), "score": score}, i
    return out


def stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if not n:
        return {"trades": 0, "win_rate": None, "avg_net_pct": None, "profit_factor": None, "avg_days": None}
    nets = [t["net_pct"] for t in trades]
    gains, losses = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
    return {
        "trades": n,
        "win_rate": round(100 * sum(1 for x in nets if x > 0) / n, 1),
        "avg_net_pct": round(sum(nets) / n, 3),
        "avg_gross_pct": round(sum(t["gross_pct"] for t in trades) / n, 3),
        "profit_factor": round(gains / losses, 2) if losses else None,
        "avg_days": round(sum(t["days"] for t in trades) / n, 1),
    }


def settings_list() -> list[dict[str, Any]]:
    out, seen = [], set()
    keys = list(GRID)
    for vals in itertools.product(*(GRID[k] for k in keys)):
        p = dict(zip(keys, vals))
        # parameters that do not apply to a family are pinned, so each setting is tried once
        if p["family"] == "pullback":
            p["channel"] = DEFAULTS["channel"]
        else:
            p["rsi_entry"] = DEFAULTS["rsi_entry"]
        key = json.dumps(p, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def portfolio_sim(data: dict[str, pd.DataFrame], p: dict[str, Any], start: pd.Timestamp,
                  end: pd.Timestamp | None = None) -> dict[str, Any]:
    """Run the book day by day: MAX_POSITIONS equal slots, strongest signals first, costs paid."""
    dates = sorted({d for df in data.values() for d in df["date"] if d >= start and (end is None or d <= end)})
    idx = {s: {d: i for i, d in enumerate(df["date"])} for s, df in data.items()}
    rows = {s: df.to_dict("records") for s, df in data.items()}
    cash, positions, curve, trades = STARTING_CASH, {}, [], 0
    for d in dates:
        for s in list(positions):
            i = idx[s].get(d)
            if i is None:
                continue
            pos, row = positions[s], rows[s][i]
            if p["family"] == "breakout" and i > 0:
                prev = rows[s][i - 1].get(f"lo{int(p['channel']) // 2}")
                if prev is not None and not pd.isna(prev):
                    pos["channel_low"] = max(pos["channel_low"], float(prev))
            pos["held"] += 1
            pos["last"] = row["close"]
            hit = exit_check(row, pos, p, pos["held"])
            if hit:
                cash += pos["qty"] * hit[1] * (1 - COST_PER_SIDE)
                del positions[s]
                trades += 1
        equity = cash + sum(q["qty"] * q["last"] for q in positions.values())
        free = MAX_POSITIONS - len(positions)
        if free > 0:
            cands = []
            for s, df in data.items():
                i = idx[s].get(d)
                if s in positions or i is None:
                    continue
                sc = entry_signal(rows[s][i], p)
                if sc is not None:
                    cands.append((sc, s, i))
            for sc, s, i in sorted(cands, reverse=True)[:free]:
                row = rows[s][i]
                qty = int(min(equity / MAX_POSITIONS, cash) / (row["close"] * (1 + COST_PER_SIDE)))
                if qty <= 0:
                    continue
                cash -= qty * row["close"] * (1 + COST_PER_SIDE)
                positions[s] = {**open_levels(row, p), "qty": qty, "held": 0, "last": row["close"]}
        curve.append((d, cash + sum(q["qty"] * q["last"] for q in positions.values())))
    if not curve:
        return {}
    vals = [v for _, v in curve]
    peak, max_dd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        max_dd = max(max_dd, 1 - v / peak)
    years = max((curve[-1][0] - curve[0][0]).days / 365.25, 1e-9)
    return {
        "start": str(curve[0][0].date()), "end": str(curve[-1][0].date()),
        "total_return_pct": round(100 * (vals[-1] / STARTING_CASH - 1), 2),
        "cagr_pct": round(100 * ((vals[-1] / STARTING_CASH) ** (1 / years) - 1), 2),
        "max_drawdown_pct": round(100 * max_dd, 2),
        "trades": trades,
        "curve": [{"date": str(d.date()), "equity": round(v, 2)} for d, v in curve[:: max(1, len(curve) // 250)]],
    }


def benchmark(bench: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp | None = None) -> dict[str, Any]:
    b = bench[(bench["date"] >= start) & ((bench["date"] <= end) if end is not None else True)]
    if b.empty:
        return {}
    c = b["close"].to_numpy()
    peak = np.maximum.accumulate(c)
    years = max((b["date"].iloc[-1] - b["date"].iloc[0]).days / 365.25, 1e-9)
    return {"total_return_pct": round(100 * (c[-1] / c[0] - 1), 2),
            "cagr_pct": round(100 * ((c[-1] / c[0]) ** (1 / years) - 1), 2),
            "max_drawdown_pct": round(100 * float(np.max(1 - c / peak)), 2),
            "curve": [{"date": str(d.date()), "equity": round(STARTING_CASH * v / c[0], 2)}
                      for d, v in list(zip(b["date"], c))[:: max(1, len(c) // 250)]]}


def with_market(df: pd.DataFrame, bench: pd.DataFrame) -> pd.DataFrame:
    """Add mkt_ok: the Nifty closed above its 200-day average that day (unknown days: True)."""
    ok = dict(zip(bench["date"], (bench["close"] > bench["sma200"]) | bench["sma200"].isna()))
    df = df.copy()
    df["mkt_ok"] = [bool(ok.get(d, True)) for d in df["date"]]
    return df


def load_data(log=print) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    bench = fetch_daily(BENCHMARK)
    data = {}
    for s in UNIVERSE:
        try:
            data[s] = with_market(fetch_daily(s), bench)
        except Exception as exc:  # noqa: BLE001
            log(f"  {s}: skipped ({exc})")
    return data, bench


def backtest(log=print) -> dict[str, Any]:
    started = time.time()
    log(f"India swing: {YEARS} years of daily bars for {len(UNIVERSE)} Nifty 50 names…")
    data, bench = load_data(log)
    dates = sorted({d for df in data.values() for d in df["date"]})
    warm = dates[min(200, len(dates) - 1)]  # the 200-day average needs a year of history first
    dates = [d for d in dates if d >= warm]
    split = dates[int(len(dates) * (1 - TEST_SHARE))]
    current = current_settings()

    def split_trades(p):
        tr, te = [], []
        for s, df in data.items():
            for t in trades_for(df, s, p):
                if t["entry_date"] < warm:
                    continue
                (tr if t["entry_date"] < split else te).append(t)
        return tr, te

    results, best, best_key = [], None, None
    for p in settings_list():
        tr, te = split_trades(p)
        a, b = stats(tr), stats(te)
        results.append({"params": p, "train": a, "test": b})
        if a["trades"] >= MIN_TRAIN_TRADES:
            key = (a["avg_net_pct"], a["profit_factor"] or 0)
            if best_key is None or key > best_key:
                best, best_key = p, key
    cur = next(r for r in results if r["params"] == {**DEFAULTS, **{k: current[k] for k in GRID}}) \
        if any(r["params"] == {**DEFAULTS, **{k: current[k] for k in GRID}} for r in results) else None
    sug = next(r for r in results if r["params"] == best) if best else None

    verdict = {"adopt": False, "reason": ""}
    if not sug:
        verdict["reason"] = f"No setting made {MIN_TRAIN_TRADES}+ trades on the training years."
    else:
        t = sug["test"]
        if t["trades"] < MIN_TEST_TRADES:
            verdict["reason"] = f"Only {t['trades']} test trades; need {MIN_TEST_TRADES}+."
        elif (t["avg_net_pct"] or 0) <= 0:
            verdict["reason"] = "The best training setting lost money after costs on the test period."
        elif (t["profit_factor"] or 0) < 1.1:
            verdict["reason"] = "Profitable on the test period, but too thinly (profit factor under 1.1)."
        else:
            verdict = {"adopt": True, "reason": "Made money after costs on a period it was not tuned on."}

    chosen = current  # the portfolio test is for the rule the paper book actually runs
    port_test = portfolio_sim(data, chosen, split)
    port_all = portfolio_sim(data, chosen, warm)
    ok_both = [r for r in results if r["train"]["trades"] >= MIN_TRAIN_TRADES and r["test"]["trades"] >= MIN_TEST_TRADES
               and (r["train"]["avg_net_pct"] or 0) > 0 and (r["test"]["avg_net_pct"] or 0) > 0]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generated_ist": datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M IST"),
        "symbols": sorted(data), "cost_pct_per_side": 100 * COST_PER_SIDE,
        "train_period": [str(warm.date()), str((split - pd.Timedelta(days=1)).date())],
        "test_period": [str(split.date()), str(dates[-1].date())],
        "settings_tried": len(results),
        "positive_on_both": len(ok_both),
        "current": cur, "suggested": sug, "verdict": verdict,
        "portfolio": {"params": chosen, "test": port_test, "all": port_all,
                      "nifty_test": benchmark(bench, split), "nifty_all": benchmark(bench, warm)},
        "top": sorted(results, key=lambda r: -(r["test"]["avg_net_pct"] or -99) if r["test"]["trades"] >= MIN_TEST_TRADES else 99)[:10],
        "seconds": round(time.time() - started, 1),
    }
    write_json_atomic(REPORT_FILE, report)
    log(f"India swing report: {verdict['reason']} ({report['seconds']}s)")
    return report


def last_report() -> dict[str, Any] | None:
    try:
        return json.loads(REPORT_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


# --------------------------------------------------------------------------- settings

def current_settings() -> dict[str, Any]:
    try:
        doc = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return {**DEFAULTS, **{k: v for k, v in doc.get("params", {}).items() if k in DEFAULTS}}
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(DEFAULTS)


def approve(params: dict[str, Any], note: str = "") -> dict[str, Any]:
    doc = {"params": {**DEFAULTS, **{k: params[k] for k in DEFAULTS if k in params}},
           "approved_at": datetime.now(timezone.utc).isoformat(), "note": note}
    write_json_atomic(SETTINGS_FILE, doc)
    return doc


# --------------------------------------------------------------------------- paper book

IST_NAME = "Asia/Kolkata"


def _now_ist() -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(IST_NAME))


def _new_book() -> dict[str, Any]:
    return {"cash": STARTING_CASH, "starting_cash": STARTING_CASH, "positions": [], "trades": [],
            "realized_pnl": 0.0, "currency": "INR", "last_scan": "", "history": []}


def load_book() -> dict[str, Any]:
    try:
        return json.loads(BOOK_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _new_book()


def _equity(book: dict[str, Any]) -> float:
    return float(book["cash"]) + sum(float(p.get("last") or p["entry"]) * int(p["qty"]) for p in book["positions"])


def scan(now: datetime | None = None, fetch=fetch_daily, log=print) -> dict[str, Any]:
    """The daily run (15:15 IST): exits first on today's bar, then new buys at today's price."""
    now = now or _now_ist()
    p = current_settings()
    book = load_book()
    today = pd.Timestamp(now.date())
    notes: list[str] = []
    data: dict[str, pd.DataFrame] = {}
    try:
        bench = fetch(BENCHMARK)
    except Exception as exc:  # noqa: BLE001
        bench = None
        notes.append(f"Nifty: no data ({exc}); market filter treated as open")
    for s in sorted(set(UNIVERSE) | {q["symbol"] for q in book["positions"]}):
        try:
            data[s] = fetch(s) if bench is None else with_market(fetch(s), bench)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{s}: no data ({exc})")

    # exits: each open position is judged on its newest daily bar (today's, while the market is open)
    for pos in list(book["positions"]):
        df = data.get(pos["symbol"])
        if df is None or df.empty:
            continue
        row = df.iloc[-1]
        if pd.Timestamp(row["date"]) <= pd.Timestamp(pos["last_bar"]):
            continue  # already judged this bar
        if p["family"] == "breakout" and len(df) > 1:
            prev = df.iloc[-2].get(f"lo{int(p['channel']) // 2}")
            if prev is not None and not pd.isna(prev):
                pos["channel_low"] = max(float(pos.get("channel_low") or 0), float(prev))
        pos["held"] = int(pos.get("held", 0)) + 1
        pos["last"] = float(row["close"])
        pos["last_bar"] = str(pd.Timestamp(row["date"]).date())
        hit = exit_check(row, pos, p, pos["held"])
        if hit:
            reason, px = hit
            qty = int(pos["qty"])
            cost = round(px * qty * COST_PER_SIDE, 2)
            book["cash"] += px * qty - cost
            pnl = round((px - pos["entry"]) * qty - cost - pos["entry_cost"], 2)
            book["realized_pnl"] = round(book["realized_pnl"] + pnl, 2)
            book["positions"].remove(pos)
            book["trades"].append({"at": now.strftime("%Y-%m-%d %H:%M IST"), "symbol": pos["symbol"], "action": "SELL",
                                   "qty": qty, "price": round(px, 2), "reason": reason, "pnl": pnl,
                                   "pnl_pct": round(100 * (px / pos["entry"] - 1 - 2 * COST_PER_SIDE), 2),
                                   "days": pos["held"], "cost": cost})
            notes.append(f"SWING SELL {qty} {pos['symbol']} @ {px:.2f} {reason} P&L Rs {pnl:.2f}")

    # entries: today's strongest signals fill the free slots
    equity = _equity(book)
    held = {q["symbol"] for q in book["positions"]}
    signals = []
    for s, df in data.items():
        if s in held or df.empty or pd.Timestamp(df.iloc[-1]["date"]) != today:
            continue
        sc = entry_signal(df.iloc[-1], p)
        if sc is not None:
            signals.append({"symbol": s, "score": round(float(sc), 3), "price": round(float(df.iloc[-1]["close"]), 2),
                            "rsi2": round(float(df.iloc[-1]["rsi2"]), 1)})
    signals.sort(key=lambda x: -x["score"])
    free = MAX_POSITIONS - len(book["positions"])
    for sig in signals[: max(free, 0)]:
        row = data[sig["symbol"]].iloc[-1]
        px = float(row["close"])
        qty = int(min(equity / MAX_POSITIONS, book["cash"]) / (px * (1 + COST_PER_SIDE)))
        if qty <= 0:
            continue
        cost = round(px * qty * COST_PER_SIDE, 2)
        book["cash"] -= px * qty + cost
        lv = open_levels(row, p)
        book["positions"].append({"symbol": sig["symbol"], "qty": qty, "entry": px, "entry_cost": cost,
                                  "stop": lv["stop"], "target": lv["target"], "channel_low": lv["channel_low"],
                                  "opened": now.strftime("%Y-%m-%d"), "last_bar": str(today.date()),
                                  "held": 0, "last": px})
        book["trades"].append({"at": now.strftime("%Y-%m-%d %H:%M IST"), "symbol": sig["symbol"], "action": "BUY",
                               "qty": qty, "price": round(px, 2), "reason": p["family"], "cost": cost})
        notes.append(f"SWING BUY {qty} {sig['symbol']} @ {px:.2f} stop {lv['stop']} target {lv['target']}")

    book["cash"] = round(book["cash"], 2)
    book["equity"] = round(_equity(book), 2)
    book["last_scan"] = now.strftime("%Y-%m-%d %H:%M IST")
    book["last_signals"] = signals[:15]
    book["history"] = [h for h in book.get("history", []) if h["date"] != str(today.date())] + \
        [{"date": str(today.date()), "equity": book["equity"]}]
    write_json_atomic(BOOK_FILE, book)
    for n in notes:
        log("  " + n)
    log(f"[{book['last_scan']}] India swing scan: {len(signals)} signal(s), {len(book['positions'])} open")
    return book


def public_book() -> dict[str, Any]:
    book = load_book()
    eq = _equity(book)
    closed = [t for t in book["trades"] if t["action"] == "SELL"]
    wins = [t for t in closed if t["pnl"] > 0]
    return {
        **{k: book.get(k) for k in ("cash", "starting_cash", "realized_pnl", "last_scan", "history", "last_signals")},
        "equity": round(eq, 2), "total_pnl": round(eq - book["starting_cash"], 2),
        "positions": book["positions"], "trades": list(reversed(book["trades"]))[:40],
        "closed_trades": len(closed),
        "win_rate": round(100 * len(wins) / len(closed), 1) if closed else None,
        "settings": current_settings(), "max_positions": MAX_POSITIONS, "cost_pct_per_side": 100 * COST_PER_SIDE,
    }


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "backtest":
        r = backtest()
        for k in ("train_period", "test_period", "settings_tried", "positive_on_both", "verdict"):
            print(k, r[k])
        for k in ("current", "suggested"):
            if r[k]:
                print(k, r[k]["params"], "\n   train", r[k]["train"], "\n   test ", r[k]["test"])
        pf = r["portfolio"]
        print("portfolio test", {k: v for k, v in pf["test"].items() if k != "curve"},
              "| nifty", {k: v for k, v in pf["nifty_test"].items() if k != "curve"})
        print("portfolio all ", {k: v for k, v in pf["all"].items() if k != "curve"},
              "| nifty", {k: v for k, v in pf["nifty_all"].items() if k != "curve"})
        for t in r["top"][:5]:
            print("top", t["params"], "train", t["train"]["avg_net_pct"], t["train"]["trades"], "test", t["test"]["avg_net_pct"], t["test"]["trades"], t["test"]["profit_factor"])
    else:
        print(json.dumps(scan(), indent=2, default=str)[:2000])
