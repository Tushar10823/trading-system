"""
Track how the holdings are doing, in the simulated account or Alpaca paper.

Two sources, both read only (nothing is placed from here):
  sim     the local simulated account (sim_broker.py), the primary one
  alpaca  the Alpaca PAPER account: balance, positions and filled orders

  python portfolio_sync.py            # sync the simulated account
  python portfolio_sync.py alpaca     # sync the Alpaca paper account

Writes, under trader/ at the repo root:
  portfolio.json                what the Trader tools read (cash, positions,
                                dated cost lots), from the primary source, so
                                Tax, Rebalance, Risk and News see the holdings
  portfolio_snapshot_sim.json   what the app's Portfolio tab shows for each
  portfolio_snapshot.json       source: each holding's gain or loss, its weight
                                against trader/targets.json, and what the same
                                dollars would be worth in SPY bought that day

Lots come from the account's filled orders (buys add a lot, sells take
shares off the oldest lots first). If those don't add up to the position,
the position becomes one lot at Alpaca's own cost basis with no date.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from json_store import write_json_atomic

REPO_ROOT = Path(__file__).resolve().parent.parent
TRADER_DIR = REPO_ROOT / "trader"
PORTFOLIO_FILE = TRADER_DIR / "portfolio.json"
SNAPSHOT_FILE = TRADER_DIR / "portfolio_snapshot.json"
TARGETS_FILE = TRADER_DIR / "targets.json"
BENCHMARK = "SPY"
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
QTY_TOLERANCE = 1e-6


def build_lots(symbol: str, qty: float, cost_basis: float, fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dated lots for one position from its fills (oldest first), or one undated lot if they don't add up."""
    lots: list[dict[str, Any]] = []
    for f in fills:
        if f["side"] == "buy":
            lots.append({"date": f["date"], "shares": f["qty"], "cost": f["qty"] * f["price"]})
            continue
        left = f["qty"]
        for lot in lots:
            take = min(lot["shares"], left)
            if take <= 0:
                continue
            per = lot["cost"] / lot["shares"]
            lot["shares"] -= take
            lot["cost"] -= per * take
            left -= take
            if left <= QTY_TOLERANCE:
                break
        lots = [l for l in lots if l["shares"] > QTY_TOLERANCE]
    if not lots or abs(sum(l["shares"] for l in lots) - qty) > max(QTY_TOLERANCE, qty * 1e-4):
        lots = [{"date": "", "shares": qty, "cost": cost_basis}]
    return [
        {"id": f"{symbol}-{i}", "date": l["date"], "shares": round(l["shares"], 9), "cost": round(l["cost"], 2)}
        for i, l in enumerate(lots, 1)
    ]


def spy_close_on(closes: dict[str, float], day: str) -> float | None:
    """SPY close on that trading day, or the last one before it."""
    earlier = [d for d in closes if d <= day]
    return closes[max(earlier)] if earlier else None


def build_snapshot(
    account: dict[str, float],
    positions: list[dict[str, Any]],
    fills_by_symbol: dict[str, list[dict[str, Any]]],
    spy_closes: dict[str, float],
    spy_now: float | None,
    targets: dict[str, float],
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(portfolio.json for the Trader tools, snapshot for the Portfolio tab)."""
    now = now or datetime.now(timezone.utc)
    port_positions, rows = [], []
    for p in positions:
        sym, qty = p["symbol"], p["qty"]
        lots = build_lots(sym, qty, p["cost_basis"], fills_by_symbol.get(sym, []))
        port_positions.append({"ticker": sym, "shares": qty, "lots": lots})
        spy_value = None
        if spy_now and all(l["date"] for l in lots):
            then = [spy_close_on(spy_closes, l["date"]) for l in lots]
            if all(then):
                spy_value = sum(l["cost"] / t * spy_now for l, t in zip(lots, then))
        rows.append({
            "ticker": sym,
            "shares": qty,
            "avg_cost": p["avg_entry_price"],
            "price": p["current_price"],
            "cost": round(p["cost_basis"], 2),
            "value": round(p["market_value"], 2),
            "pl": round(p["unrealized_pl"], 2),
            "pl_pct": round(100 * p["unrealized_pl"] / p["cost_basis"], 2) if p["cost_basis"] else None,
            "first_buy": min((l["date"] for l in lots if l["date"]), default=""),
            "spy_value": round(spy_value, 2) if spy_value is not None else None,
            "vs_spy": round(p["market_value"] - spy_value, 2) if spy_value is not None else None,
        })
    invested = sum(r["value"] for r in rows)
    # Weights and targets are % of the whole account (cash included), with the cash buffer
    # and per-stock cap applied: the same numbers trader-rebalance trades on.
    total = account["cash"] + invested
    capped = capped_target_pcts(targets, total)
    for r in rows:
        r["target_pct"] = capped.get(r["ticker"])
        r["weight_pct"] = round(100 * r["value"] / total, 2) if total else None
        r["drift_pts"] = round(r["weight_pct"] - r["target_pct"], 2) if r["target_pct"] is not None and r["weight_pct"] is not None else None
    cost = sum(r["cost"] for r in rows)
    pl = sum(r["pl"] for r in rows)
    compared = [r for r in rows if r["spy_value"] is not None]
    totals = {
        "cost": round(cost, 2),
        "value": round(invested, 2),
        "pl": round(pl, 2),
        "pl_pct": round(100 * pl / cost, 2) if cost else None,
        "spy_value": round(sum(r["spy_value"] for r in compared), 2) if compared else None,
        "spy_cost": round(sum(r["cost"] for r in compared), 2) if compared else None,
    }
    if compared:
        tc, tv = totals["spy_cost"], sum(r["value"] for r in compared)
        totals["spy_pl_pct"] = round(100 * (totals["spy_value"] - tc) / tc, 2) if tc else None
        totals["mine_pl_pct_same"] = round(100 * (tv - tc) / tc, 2) if tc else None
    portfolio = {"cash": round(account["cash"], 2), "positions": port_positions,
                 "source": "Alpaca paper account (portfolio_sync.py)", "as_of": now.isoformat()}
    snapshot = {
        "as_of": now.isoformat(),
        "as_of_ist": now.astimezone(IST).strftime("%Y-%m-%d %H:%M IST"),
        "account": {"cash": round(account["cash"], 2), "equity": round(account["equity"], 2), "paper": True},
        "positions": sorted(rows, key=lambda r: -r["value"]),
        "totals": totals,
        "benchmark": BENCHMARK,
        "targets_source": targets.get("_source", ""),
    }
    return portfolio, snapshot


def _rebalance_module():
    import importlib.util

    import trader_bridge

    path = trader_bridge.SKILLS_DIR / "trader-rebalance" / "rebalance.py"
    spec = importlib.util.spec_from_file_location("trader_rebalance", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def capped_target_pcts(targets: dict[str, Any], total: float) -> dict[str, float]:
    """Target % of the whole account per ticker, after the cash buffer and per-stock cap,
    using trader-rebalance's own capped_targets(). Raw target weights if that can't run."""
    weights = {k: float(v) for k, v in targets.items() if not k.startswith("_")}
    if not weights or total <= 0:
        return {}
    try:
        import trader_bridge

        cfg = trader_bridge.load_config()
        reb = _rebalance_module()
        buf = total * float(cfg.get("cash_buffer_pct", 10)) / 100
        cap = total * float(cfg.get("max_position_pct", 25)) / 100
        dollars = reb.capped_targets(reb.parse_targets({"weights": [{"ticker": t, "weight": w} for t, w in weights.items()]}),
                                     total - buf, cap)
        return {t: round(100 * d / total, 2) for t, d in dollars.items()}
    except Exception:  # noqa: BLE001
        return {t: round(w, 2) for t, w in weights.items()}


def _read_targets() -> dict[str, Any]:
    try:
        doc = json.loads(TARGETS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    out: dict[str, Any] = {str(w["ticker"]).upper(): float(w["weight"]) for w in doc.get("weights", [])}
    out["_source"] = doc.get("source", "")
    return out


def _fetch() -> tuple[dict[str, float], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Account, positions and filled orders from the Alpaca PAPER account. Read only."""
    from alpaca.trading.client import TradingClient
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    from market_data import load_keys

    key, secret = load_keys()
    client = TradingClient(key, secret, paper=True)
    acct = client.get_account()
    account = {"cash": float(acct.cash), "equity": float(acct.equity)}
    positions = [{
        "symbol": str(p.symbol).upper(),
        "qty": float(p.qty),
        "avg_entry_price": float(p.avg_entry_price),
        "current_price": float(p.current_price),
        "cost_basis": float(p.cost_basis),
        "market_value": float(p.market_value),
        "unrealized_pl": float(p.unrealized_pl),
    } for p in client.get_all_positions()]

    fills: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if positions:
        orders = client.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.CLOSED, limit=500, nested=False,
            symbols=[p["symbol"] for p in positions],
            after=datetime.now(timezone.utc) - timedelta(days=365 * 2),
        ))
        for o in orders:
            qty = float(o.filled_qty or 0)
            if qty <= 0 or not o.filled_at or o.filled_avg_price is None:
                continue
            fills[str(o.symbol).upper()].append({
                "side": str(o.side.value if hasattr(o.side, "value") else o.side).lower(),
                "qty": qty,
                "price": float(o.filled_avg_price),
                "date": o.filled_at.astimezone(ET).strftime("%Y-%m-%d"),
                "at": o.filled_at.isoformat(),
            })
        for sym in fills:
            fills[sym].sort(key=lambda f: f["at"])
    return account, positions, fills


def _spy(first_day: str) -> tuple[dict[str, float], float | None]:
    from market_data import fetch_daily_bars, fetch_latest_prices

    days = (date.today() - date.fromisoformat(first_day)).days + 10 if first_day else 10
    df = fetch_daily_bars(BENCHMARK, calendar_days=max(days, 10))
    closes = {pd_ts.astimezone(ET).strftime("%Y-%m-%d"): float(c) for pd_ts, c in zip(df["date"], df["close"])}
    now = fetch_latest_prices([BENCHMARK]).get(BENCHMARK) or (float(df["close"].iloc[-1]) if len(df) else None)
    return closes, now


def _fetch_sim() -> tuple[dict[str, float], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """The local simulated account (sim_broker.py) in the same shape as _fetch()."""
    import sim_broker
    from market_data import fetch_latest_prices

    acct = sim_broker.load()
    prices = fetch_latest_prices(list(acct["positions"])) if acct["positions"] else {}
    positions = []
    for sym, p in sorted(acct["positions"].items()):
        cost = sum(l["cost"] for l in p["lots"])
        px = prices.get(sym) or (cost / p["shares"] if p["shares"] else 0.0)
        positions.append({"symbol": sym, "qty": p["shares"], "avg_entry_price": round(cost / p["shares"], 4) if p["shares"] else 0.0,
                          "current_price": px, "cost_basis": cost, "market_value": p["shares"] * px,
                          "unrealized_pl": p["shares"] * px - cost})
    fills: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in acct["orders"]:
        if o["status"] == "filled":
            fills[o["symbol"]].append({"side": o["side"], "qty": o["filled_qty"], "price": o["filled_price"],
                                       "date": datetime.fromisoformat(o["filled_at"]).astimezone(ET).strftime("%Y-%m-%d"),
                                       "at": o["filled_at"]})
    equity = acct["cash"] + sum(p["market_value"] for p in positions)
    return {"cash": acct["cash"], "equity": equity}, positions, fills


SOURCES = {
    "sim": {"label": "Simulated account (local)", "fetch": _fetch_sim, "snapshot": TRADER_DIR / "portfolio_snapshot_sim.json"},
    "alpaca": {"label": "Alpaca paper account", "fetch": _fetch, "snapshot": SNAPSHOT_FILE},
}
PRIMARY = "sim"  # its holdings go to trader/portfolio.json for the Trader tools


def sync(source: str = PRIMARY) -> dict[str, Any]:
    """Read the source, write its snapshot (and portfolio.json for the primary one), and return the snapshot."""
    src = SOURCES[source]
    account, positions, fills = src["fetch"]()
    first = min((f["date"] for fs in fills.values() for f in fs), default="")
    spy_closes, spy_now = _spy(first) if positions else ({}, None)
    portfolio, snapshot = build_snapshot(account, positions, fills, spy_closes, spy_now, _read_targets())
    snapshot.update(source=source, source_label=src["label"])
    if source == "sim":
        import sim_broker

        acct = sim_broker.load()
        snapshot["account"].update(starting_cash=acct["starting_cash"], realized_pnl=acct.get("realized_pnl", 0.0))
        snapshot["orders"] = list(reversed(acct["orders"][-30:]))
    if source == PRIMARY:
        write_json_atomic(PORTFOLIO_FILE, portfolio)
    write_json_atomic(src["snapshot"], snapshot)
    return snapshot


def last_snapshot(source: str = PRIMARY) -> dict[str, Any] | None:
    try:
        return json.loads(SOURCES[source]["snapshot"].read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


if __name__ == "__main__":
    import sys

    s = sync(sys.argv[1] if len(sys.argv) > 1 else PRIMARY)
    t = s["totals"]
    print(f"{s['source_label']} · {s['as_of_ist']} · cash ${s['account']['cash']:,.2f} · equity ${s['account']['equity']:,.2f}")
    for r in s["positions"]:
        spy = f" · same $ in SPY ${r['spy_value']:,.2f}" if r["spy_value"] is not None else ""
        print(f"  {r['ticker']:6} {r['shares']:>10.4f} sh  cost ${r['cost']:>10,.2f}  now ${r['value']:>10,.2f}  "
              f"{r['pl']:+,.2f} ({r['pl_pct']:+.2f}%){spy}")
    if s["positions"]:
        print(f"  total  cost ${t['cost']:,.2f}  now ${t['value']:,.2f}  {t['pl']:+,.2f} ({t['pl_pct']:+.2f}%)")
    else:
        print("  no open positions")
    print(f"Wrote {SOURCES[s['source']]['snapshot']}" + (f" and {PORTFOLIO_FILE}" if s["source"] == PRIMARY else ""))
