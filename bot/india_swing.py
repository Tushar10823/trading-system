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

COST_PER_SIDE = 0.0015       # stocks: STT, stamp, exchange, GST, slippage (delivery)
DP_CHARGE = 15.93            # depository charge per scrip on each day it is sold (Rs 13.5 + GST)
STARTING_CASH = 10_000.0
MAX_POSITIONS = 2            # slots of half the book each: fewer, bigger trades pay the DP charge less often
ETF = "NIFTYBEES"            # idle cash is parked in this Nifty 50 ETF
ETF_COST_PER_SIDE = 0.0005   # stamp, exchange, GST, slippage on the ETF
MIN_ETF_BUY = 500.0          # do not park less than this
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
BENCHMARK = "^NSEI"          # the market filter; the "held" comparison uses the ETF itself

DEFAULTS: dict[str, Any] = {
    "family": "pullback", "rsi_entry": 10, "channel": 55, "trend_filter": True,
    "stop_atr": 3.0, "target_atr": None, "max_hold": 10, "market_filter": False,
    "park_etf": True, "slots": MAX_POSITIONS,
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


def new_book(cash: float = STARTING_CASH) -> dict[str, Any]:
    return {"cash": cash, "starting_cash": cash, "positions": [], "etf_units": 0, "etf_cost": 0.0,
            "trades": [], "realized_pnl": 0.0, "charges": 0.0, "currency": "INR", "last_scan": "", "history": []}


def book_equity(book: dict[str, Any], etf_px: float | None = None) -> float:
    etf_px = etf_px if etf_px is not None else float(book.get("etf_last") or 0)
    return float(book["cash"]) + sum(float(q.get("last") or q["entry"]) * int(q["qty"]) for q in book["positions"]) \
        + int(book.get("etf_units") or 0) * etf_px


def _etf_trade(book: dict[str, Any], units: int, px: float, when: str, log: list[str]) -> None:
    """Buy (units > 0) or sell (units < 0) the parking ETF; a sale pays one DP charge."""
    if not units:
        return
    value = abs(units) * px
    fee = round(value * ETF_COST_PER_SIDE, 2) + (DP_CHARGE if units < 0 else 0.0)
    book["cash"] += (-value if units > 0 else value) - fee
    book["charges"] = round(book.get("charges", 0.0) + fee, 2)
    book["etf_units"] = int(book.get("etf_units") or 0) + units
    book["trades"].append({"at": when, "symbol": ETF, "action": "PARK" if units > 0 else "UNPARK",
                           "qty": abs(units), "price": round(px, 2), "reason": "idle cash" if units > 0 else "fund a buy",
                           "cost": round(fee, 2)})
    log.append(f"{'PARK' if units > 0 else 'UNPARK'} {abs(units)} {ETF} @ {px:.2f} (fees Rs {fee:.2f})")


def step(book: dict[str, Any], bars: dict[str, tuple], etf_px: float | None, p: dict[str, Any],
         today: pd.Timestamp, when: str) -> list[str]:
    """One trading day for the book, the same in the backtest and the live 15:15 scan.

    bars: symbol -> (today's row, the row before), today's row dated `today` when the stock traded.
    1. Exits on today's bar (stop / target / rule / time). A sale pays costs and one DP charge.
    2. Buys: the strongest signals fill free slots of equity/slots each, whole shares only
       (a stock dearer than a slot is skipped). Cash comes from idle cash first; if short, ETF
       units are sold (one DP charge).
    3. Parking: cash above one slot's worth goes into the ETF, so the next buy rarely needs a sale.
    """
    log: list[str] = []
    slots = int(p.get("slots") or MAX_POSITIONS)
    if etf_px:
        book["etf_last"] = float(etf_px)
    # 1. exits
    for pos in list(book["positions"]):
        row, prev = bars.get(pos["symbol"], (None, None))
        if row is None or pd.Timestamp(row["date"]) <= pd.Timestamp(pos["last_bar"]):
            continue
        if p["family"] == "breakout" and prev is not None:
            lo = prev.get(f"lo{int(p['channel']) // 2}")
            if lo is not None and not pd.isna(lo):
                pos["channel_low"] = max(float(pos.get("channel_low") or 0), float(lo))
        pos["held"] = int(pos.get("held", 0)) + 1
        pos["last"] = float(row["close"])
        pos["last_bar"] = str(pd.Timestamp(row["date"]).date())
        hit = exit_check(row, pos, p, pos["held"])
        if not hit:
            continue
        reason, px = hit
        qty = int(pos["qty"])
        fee = round(px * qty * COST_PER_SIDE, 2) + DP_CHARGE
        book["cash"] += px * qty - fee
        book["charges"] = round(book.get("charges", 0.0) + fee, 2)
        pnl = round((px - pos["entry"]) * qty - fee - pos["entry_cost"], 2)
        book["realized_pnl"] = round(book["realized_pnl"] + pnl, 2)
        book["positions"].remove(pos)
        book["trades"].append({"at": when, "symbol": pos["symbol"], "action": "SELL", "qty": qty, "price": round(px, 2),
                               "reason": reason, "pnl": pnl,
                               "pnl_pct": round(100 * pnl / (pos["entry"] * qty), 2), "days": pos["held"],
                               "cost": round(fee, 2)})
        log.append(f"SWING SELL {qty} {pos['symbol']} @ {px:.2f} {reason} P&L Rs {pnl:.2f} (fees Rs {fee:.2f})")

    # 2. buys
    signals = []
    held = {q["symbol"] for q in book["positions"]}
    for sym, (row, _) in bars.items():
        if sym in held or row is None or pd.Timestamp(row["date"]) != today:
            continue
        sc = entry_signal(row, p)
        if sc is not None:
            signals.append({"symbol": sym, "score": round(float(sc), 3), "price": round(float(row["close"]), 2),
                            "rsi2": round(float(row.get("rsi2") or 0), 1)})
    signals.sort(key=lambda x: -x["score"])
    slot = book_equity(book, etf_px) / slots
    buys = []
    for sig in signals:
        if len(book["positions"]) + len(buys) >= slots:
            break
        px = sig["price"]
        qty = int(slot // (px * (1 + COST_PER_SIDE)))
        if qty <= 0:
            sig["skipped"] = f"one share costs more than a slot (Rs {slot:,.0f})"
            continue
        buys.append((sig, qty, round(px * qty * (1 + COST_PER_SIDE), 2)))
    need = sum(b[2] for b in buys) - book["cash"]
    if need > 0 and etf_px and book.get("etf_units"):
        units = min(int(book["etf_units"]), math.ceil((need + DP_CHARGE) / (etf_px * (1 - ETF_COST_PER_SIDE))))
        _etf_trade(book, -units, etf_px, when, log)
    for sig, qty, total in buys:
        if total > book["cash"]:
            sig["skipped"] = "not enough cash"
            continue
        row = bars[sig["symbol"]][0]
        px = float(row["close"])
        cost = round(total - px * qty, 2)
        book["cash"] -= total
        book["charges"] = round(book.get("charges", 0.0) + cost, 2)
        lv = open_levels(row, p)
        book["positions"].append({"symbol": sig["symbol"], "qty": qty, "entry": px, "entry_cost": cost,
                                  "stop": lv["stop"], "target": lv["target"], "channel_low": lv["channel_low"],
                                  "opened": str(today.date()), "last_bar": str(today.date()), "held": 0, "last": px})
        book["trades"].append({"at": when, "symbol": sig["symbol"], "action": "BUY", "qty": qty, "price": round(px, 2),
                               "reason": p["family"], "cost": cost})
        log.append(f"SWING BUY {qty} {sig['symbol']} @ {px:.2f}")

    # 3. park what one slot of cash does not need
    if p.get("park_etf") and etf_px:
        spare = book["cash"] - book_equity(book, etf_px) / slots
        if spare >= MIN_ETF_BUY:
            _etf_trade(book, int(spare // (etf_px * (1 + ETF_COST_PER_SIDE))), etf_px, when, log)
    book["cash"] = round(book["cash"], 2)
    book["equity"] = round(book_equity(book, etf_px), 2)
    book["last_signals"] = signals[:15]
    return log


def portfolio_sim(data: dict[str, pd.DataFrame], p: dict[str, Any], start: pd.Timestamp,
                  end: pd.Timestamp | None = None, etf: pd.DataFrame | None = None,
                  cash: float = STARTING_CASH) -> dict[str, Any]:
    """The paper book replayed day by day through step(), costs and DP charges included."""
    dates = sorted({d for df in data.values() for d in df["date"] if d >= start and (end is None or d <= end)})
    idx = {s: {d: i for i, d in enumerate(df["date"])} for s, df in data.items()}
    rows = {s: df.to_dict("records") for s, df in data.items()}
    etf_close = dict(zip(etf["date"], etf["close"])) if etf is not None else {}
    book, curve, etf_px = new_book(cash), [], None
    for d in dates:
        etf_px = etf_close.get(d, etf_px)
        bars = {}
        for s in data:
            i = idx[s].get(d)
            if i is not None:
                bars[s] = (rows[s][i], rows[s][i - 1] if i else None)
        step(book, bars, etf_px, p, d, str(d.date()))
        curve.append((d, book_equity(book, etf_px)))
    if not curve:
        return {}
    vals = [v for _, v in curve]
    peak, max_dd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        max_dd = max(max_dd, 1 - v / peak)
    years = max((curve[-1][0] - curve[0][0]).days / 365.25, 1e-9)
    sells = [t for t in book["trades"] if t["action"] == "SELL"]
    return {
        "start": str(curve[0][0].date()), "end": str(curve[-1][0].date()), "starting_cash": cash,
        "total_return_pct": round(100 * (vals[-1] / cash - 1), 2),
        "cagr_pct": round(100 * ((vals[-1] / cash) ** (1 / years) - 1), 2),
        "max_drawdown_pct": round(100 * max_dd, 2),
        "trades": len(sells),
        "win_rate": round(100 * sum(1 for t in sells if t["pnl"] > 0) / len(sells), 1) if sells else None,
        "charges": round(book["charges"], 2),
        "swing_pnl": round(sum(t["pnl"] for t in sells), 2),
        "curve": [{"date": str(d.date()), "equity": round(v, 2)} for d, v in curve[:: max(1, len(curve) // 250)]],
    }


def benchmark(bench: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp | None = None) -> dict[str, Any]:
    """Buy the ETF once on the first day (one buy's fees) and hold it."""
    b = bench[(bench["date"] >= start) & ((bench["date"] <= end) if end is not None else True)]
    if b.empty:
        return {}
    c = b["close"].to_numpy()
    peak = np.maximum.accumulate(c)
    years = max((b["date"].iloc[-1] - b["date"].iloc[0]).days / 365.25, 1e-9)
    return {"total_return_pct": round(100 * ((1 - ETF_COST_PER_SIDE) * c[-1] / c[0] - 1), 2),
            "cagr_pct": round(100 * ((c[-1] / c[0]) ** (1 / years) - 1), 2),
            "max_drawdown_pct": round(100 * float(np.max(1 - c / peak)), 2),
            "curve": [{"date": str(d.date()), "equity": round(STARTING_CASH * (1 - ETF_COST_PER_SIDE) * v / c[0], 2)}
                      for d, v in list(zip(b["date"], c))[:: max(1, len(c) // 250)]]}


def with_market(df: pd.DataFrame, bench: pd.DataFrame) -> pd.DataFrame:
    """Add mkt_ok: the Nifty closed above its 200-day average that day (unknown days: True)."""
    ok = dict(zip(bench["date"], (bench["close"] > bench["sma200"]) | bench["sma200"].isna()))
    df = df.copy()
    df["mkt_ok"] = [bool(ok.get(d, True)) for d in df["date"]]
    return df


def load_data(log=print) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame]:
    bench = fetch_daily(BENCHMARK)
    data = {}
    for s in UNIVERSE:
        try:
            data[s] = with_market(fetch_daily(s), bench)
        except Exception as exc:  # noqa: BLE001
            log(f"  {s}: skipped ({exc})")
    return data, bench, fetch_daily(ETF)


def backtest(log=print) -> dict[str, Any]:
    started = time.time()
    log(f"India swing: {YEARS} years of daily bars for {len(UNIVERSE)} Nifty 50 names…")
    data, bench, etf = load_data(log)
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
    want = {k: current[k] for k in GRID}
    cur = next((r for r in results if r["params"] == want), None)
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
    port_test = portfolio_sim(data, chosen, split, etf=etf)
    port_all = portfolio_sim(data, chosen, warm, etf=etf)
    no_park = {**chosen, "park_etf": False}
    port_cash_test = portfolio_sim(data, no_park, split, etf=etf)
    port_cash_all = portfolio_sim(data, no_park, warm, etf=etf)
    ok_both = [r for r in results if r["train"]["trades"] >= MIN_TRAIN_TRADES and r["test"]["trades"] >= MIN_TEST_TRADES
               and (r["train"]["avg_net_pct"] or 0) > 0 and (r["test"]["avg_net_pct"] or 0) > 0]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generated_ist": datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M IST"),
        "symbols": sorted(data), "cost_pct_per_side": 100 * COST_PER_SIDE, "dp_charge": DP_CHARGE,
        "starting_cash": STARTING_CASH, "slots": current.get("slots"), "etf": ETF,
        "train_period": [str(warm.date()), str((split - pd.Timedelta(days=1)).date())],
        "test_period": [str(split.date()), str(dates[-1].date())],
        "settings_tried": len(results),
        "positive_on_both": len(ok_both),
        "current": cur, "suggested": sug, "verdict": verdict,
        "portfolio": {"params": chosen, "test": port_test, "all": port_all,
                      "cash_test": {k: v for k, v in port_cash_test.items() if k != "curve"},
                      "cash_all": {k: v for k, v in port_cash_all.items() if k != "curve"},
                      "nifty_test": benchmark(etf, split), "nifty_all": benchmark(etf, warm)},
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


def load_book() -> dict[str, Any]:
    try:
        return json.loads(BOOK_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return new_book()


def scan(now: datetime | None = None, fetch=fetch_daily, log=print) -> dict[str, Any]:
    """The daily run (15:15 IST): step() on today's bars, filled at the 15:15 price."""
    now = now or _now_ist()
    p = current_settings()
    book = load_book()
    today = pd.Timestamp(now.date())
    notes: list[str] = []
    try:
        bench = fetch(BENCHMARK)
    except Exception as exc:  # noqa: BLE001
        bench = None
        notes.append(f"Nifty: no data ({exc}); market filter treated as open")
    etf_px = None
    try:
        e = fetch(ETF)
        etf_px = float(e.iloc[-1]["close"])
    except Exception as exc:  # noqa: BLE001
        notes.append(f"{ETF}: no data ({exc}); cash stays unparked today")
    bars = {}
    for s in sorted(set(UNIVERSE) | {q["symbol"] for q in book["positions"]}):
        try:
            df = fetch(s) if bench is None else with_market(fetch(s), bench)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{s}: no data ({exc})")
            continue
        if not df.empty:
            bars[s] = (df.iloc[-1].to_dict(), df.iloc[-2].to_dict() if len(df) > 1 else None)
    notes += step(book, bars, etf_px, p, today, now.strftime("%Y-%m-%d %H:%M IST"))
    book["last_scan"] = now.strftime("%Y-%m-%d %H:%M IST")
    book["history"] = [h for h in book.get("history", []) if h["date"] != str(today.date())] + \
        [{"date": str(today.date()), "equity": book["equity"]}]
    write_json_atomic(BOOK_FILE, book)
    for n in notes:
        log("  " + n)
    log(f"[{book['last_scan']}] India swing scan: {len(book['last_signals'])} signal(s), {len(book['positions'])} open, "
        f"{book.get('etf_units', 0)} {ETF} units parked")
    return book


def public_book() -> dict[str, Any]:
    book = load_book()
    eq = book_equity(book)
    closed = [t for t in book["trades"] if t["action"] == "SELL"]
    wins = [t for t in closed if t["pnl"] > 0]
    p = current_settings()
    return {
        **{k: book.get(k) for k in ("cash", "starting_cash", "realized_pnl", "last_scan", "history", "last_signals",
                                    "etf_units", "etf_last", "charges")},
        "etf": ETF, "etf_value": round(int(book.get("etf_units") or 0) * float(book.get("etf_last") or 0), 2),
        "equity": round(eq, 2), "total_pnl": round(eq - book["starting_cash"], 2),
        "positions": book["positions"], "trades": list(reversed(book["trades"]))[:40],
        "closed_trades": len(closed),
        "win_rate": round(100 * len(wins) / len(closed), 1) if closed else None,
        "settings": p, "max_positions": int(p.get("slots") or MAX_POSITIONS),
        "cost_pct_per_side": 100 * COST_PER_SIDE, "dp_charge": DP_CHARGE,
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
        print("cash only test", pf["cash_test"], "\ncash only all ", pf["cash_all"])
        print("portfolio test", {k: v for k, v in pf["test"].items() if k != "curve"},
              "| nifty", {k: v for k, v in pf["nifty_test"].items() if k != "curve"})
        print("portfolio all ", {k: v for k, v in pf["all"].items() if k != "curve"},
              "| nifty", {k: v for k, v in pf["nifty_all"].items() if k != "curve"})
        for t in r["top"][:5]:
            print("top", t["params"], "train", t["train"]["avg_net_pct"], t["train"]["trades"], "test", t["test"]["avg_net_pct"], t["test"]["trades"], t["test"]["profit_factor"])
    else:
        print(json.dumps(scan(), indent=2, default=str)[:2000])
