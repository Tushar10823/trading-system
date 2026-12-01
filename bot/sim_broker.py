"""
A simulated broker that runs only on this PC: your own paper account.

Nothing here talks to a real broker. Orders are recorded in
trader/sim_account.json and "filled" against the live IEX price from
Alpaca's market data (read only), so the account behaves like a paper
account without anyone clicking anything:

- every order is checked by trader-risk against this account first;
  a BLOCK is recorded as rejected with the reasons
- market orders fill at the latest price while NYSE is open
  (nyse_calendar.py), plus SLIPPAGE_BPS against you; dollar (notional)
  orders buy fractional shares
- an order placed while the market is closed waits and fills on the
  first check after the next open (the app checks every minute)
- sells take shares off the oldest lots first; no shorts, no margin

  python sim_broker.py status                 # cash, holdings, recent orders
  python sim_broker.py submit                 # send every order in trader/orders.json
  python sim_broker.py process                # fill waiting orders if the market is open
  python sim_broker.py reset --cash 100       # start over with this much cash
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import nyse_calendar
import trader_bridge
from json_store import locked, write_json_atomic

TRADER_DIR = trader_bridge.TRADER_DIR
ACCOUNT_FILE = TRADER_DIR / "sim_account.json"
ORDERS_FILE = TRADER_DIR / "orders.json"
SLIPPAGE_BPS = 2.0  # 0.02% worse than the quote on every fill
QTY_DP = 6
ET = ZoneInfo("America/New_York")

PriceFetcher = Callable[[list[str]], dict[str, float]]


def live_prices(symbols: list[str]) -> dict[str, float]:
    from market_data import fetch_latest_prices

    return fetch_latest_prices(symbols)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_account(cash: float) -> dict[str, Any]:
    return {"starting_cash": round(cash, 2), "cash": round(cash, 2), "positions": {}, "orders": [],
            "created_at": _now().isoformat(), "kind": "local simulation (sim_broker.py), not a real broker"}


@locked
def load(default_cash: float | None = None) -> dict[str, Any]:
    try:
        return json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        cash = default_cash if default_cash is not None else float(trader_bridge.load_config().get("budget") or 0)
        acct = new_account(cash)
        write_json_atomic(ACCOUNT_FILE, acct)
        return acct
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"simulated account {ACCOUNT_FILE} is unreadable ({exc}); left as is") from exc


@locked
def save(acct: dict[str, Any]) -> None:
    write_json_atomic(ACCOUNT_FILE, acct)


def as_portfolio(acct: dict[str, Any]) -> dict[str, Any]:
    """The account in the Trader tools' portfolio.json shape."""
    return {"cash": round(acct["cash"], 2), "positions": [
        {"ticker": sym, "shares": p["shares"], "lots": p["lots"]} for sym, p in sorted(acct["positions"].items())]}


def _placed_today(acct: dict[str, Any], today: str) -> dict[str, Any]:
    return {"orders": [{"symbol": o["symbol"], "side": o["side"], "status": "placed", "date": today}
                       for o in acct["orders"] if o["status"] in ("pending", "filled") and o["submitted_date"] == today]}


def _risk_reasons(acct: dict[str, Any], order: dict[str, Any], price: float, prices: dict[str, float]) -> list[str]:
    try:
        cfg = trader_bridge.load_config()
        today = datetime.now(ET).strftime("%Y-%m-%d")
        marks = {**prices, order["symbol"]: price}
        res = trader_bridge._risk().check([order], cfg, as_portfolio(acct), marks, _placed_today(acct, today), today)
        return list(res["results"][0]["reasons"])
    except Exception as exc:  # noqa: BLE001
        return [f"risk check could not run: {exc}"]


def _clean(order: dict[str, Any]) -> dict[str, Any]:
    o = {"symbol": str(order["symbol"]).upper().strip(), "side": str(order["side"]).lower(),
         "type": str(order.get("type", "market")).lower(), "time_in_force": str(order.get("time_in_force", "day")).lower()}
    for k in ("qty", "notional"):
        if order.get(k) not in (None, ""):
            o[k] = str(order[k])
    return o


@locked
def submit(order: dict[str, Any], fetch: PriceFetcher = live_prices, now: datetime | None = None) -> dict[str, Any]:
    """Risk-check one order and record it; fills at once if the market is open."""
    now = now or _now()
    acct = load()
    o = _clean(order)
    rec = {"id": uuid.uuid4().hex[:10], **o, "submitted_at": now.isoformat(),
           "submitted_date": now.astimezone(ET).strftime("%Y-%m-%d"), "status": "pending", "why": order.get("why", "")}
    if o["type"] != "market":
        rec.update(status="rejected", reasons=["only market orders are simulated"])
    else:
        held = list(acct["positions"])
        prices = fetch(sorted(set(held + [o["symbol"]])))
        price = prices.get(o["symbol"])
        if not price:
            rec.update(status="rejected", reasons=[f"no live price for {o['symbol']}"])
        else:
            reasons = _risk_reasons(acct, o, price, prices)
            if reasons:
                rec.update(status="rejected", reasons=reasons)
    acct["orders"].append(rec)
    save(acct)
    if rec["status"] == "pending":
        process(fetch=fetch, now=now)
        rec = next(r for r in load()["orders"] if r["id"] == rec["id"])
    return rec


def _fill(acct: dict[str, Any], rec: dict[str, Any], quote: float, now: datetime) -> None:
    buy = rec["side"] == "buy"
    price = quote * (1 + SLIPPAGE_BPS / 10_000) if buy else quote * (1 - SLIPPAGE_BPS / 10_000)
    if rec.get("notional"):
        qty = round(float(rec["notional"]) / price, QTY_DP)
    else:
        qty = float(rec["qty"])
    value = round(qty * price, 2)
    sym = rec["symbol"]
    pos = acct["positions"].get(sym, {"shares": 0.0, "lots": []})
    if buy:
        if value > acct["cash"] + 0.005:
            rec.update(status="rejected", reasons=[f"not enough cash at fill: needs ${value:,.2f}, has ${acct['cash']:,.2f}"])
            return
        acct["cash"] = round(acct["cash"] - value, 2)
        pos["lots"].append({"id": f"{sym}-{len(pos['lots']) + 1}", "date": now.astimezone(ET).strftime("%Y-%m-%d"),
                            "shares": qty, "cost": value})
        pos["shares"] = round(pos["shares"] + qty, QTY_DP)
    else:
        if qty > pos["shares"] + 1e-9:
            rec.update(status="rejected", reasons=[f"selling {qty} {sym} but only {pos['shares']} held; no shorts"])
            return
        left, realized = qty, 0.0
        for lot in pos["lots"]:
            take = min(lot["shares"], left)
            if take <= 0:
                continue
            per = lot["cost"] / lot["shares"]
            realized += take * price - per * take
            lot["cost"] = round(lot["cost"] - per * take, 2)
            lot["shares"] = round(lot["shares"] - take, QTY_DP)
            left -= take
        pos["lots"] = [l for l in pos["lots"] if l["shares"] > 1e-9]
        pos["shares"] = round(pos["shares"] - qty, QTY_DP)
        acct["cash"] = round(acct["cash"] + value, 2)
        acct["realized_pnl"] = round(acct.get("realized_pnl", 0.0) + realized, 2)
    if pos["shares"] > 1e-9:
        acct["positions"][sym] = pos
    else:
        acct["positions"].pop(sym, None)
    rec.update(status="filled", filled_at=now.isoformat(), filled_qty=qty, filled_price=round(price, 4),
               filled_value=value, quote=round(quote, 4))


@locked
def process(fetch: PriceFetcher = live_prices, now: datetime | None = None) -> list[dict[str, Any]]:
    """Fill every waiting order if NYSE is open. Returns the orders that changed."""
    now = now or _now()
    if not nyse_calendar.is_open(now):
        return []
    acct = load()
    waiting = [r for r in acct["orders"] if r["status"] == "pending"]
    if not waiting:
        return []
    prices = fetch(sorted({r["symbol"] for r in waiting}))
    changed = []
    for rec in waiting:
        quote = prices.get(rec["symbol"])
        if quote:
            _fill(acct, rec, quote, now)
            changed.append(rec)
    save(acct)
    return changed


@locked
def submit_proposed(fetch: PriceFetcher = live_prices) -> list[dict[str, Any]]:
    """Send every order in trader/orders.json once, in file order, then mark the file as sent."""
    doc = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
    if isinstance(doc, dict) and doc.get("sent_to_sim_at"):
        raise RuntimeError(f"these orders were already sent to the simulated account at {doc['sent_to_sim_at']}; "
                           "run trader-budget or trader-rebalance for new ones")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    results = [submit(o, fetch=fetch) for o in orders]
    if isinstance(doc, dict):
        doc.update(status="sent to simulated account", sent_to_sim_at=_now().isoformat())
        write_json_atomic(ORDERS_FILE, doc)
    return results


@locked
def reset(cash: float) -> dict[str, Any]:
    acct = new_account(cash)
    save(acct)
    return acct


def describe(rec: dict[str, Any]) -> str:
    amount = f"${float(rec['notional']):,.2f} of" if rec.get("notional") else f"{rec.get('qty')}"
    head = f"{rec['side'].upper()} {amount} {rec['symbol']}"
    if rec["status"] == "filled":
        return f"FILLED  {head}: {rec['filled_qty']} sh @ ${rec['filled_price']:,.2f} = ${rec['filled_value']:,.2f}"
    if rec["status"] == "pending":
        return f"WAITING {head}: market closed ({nyse_calendar.closed_reason()}), fills after the open"
    return f"REJECTED {head}: " + "; ".join(rec.get("reasons", []))


def main() -> None:
    ap = argparse.ArgumentParser(description="Local simulated broker (no real broker involved)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("submit", help="send every order in trader/orders.json")
    sub.add_parser("process", help="fill waiting orders if the market is open")
    r = sub.add_parser("reset", help="start over")
    r.add_argument("--cash", type=float, required=True)
    a = ap.parse_args()
    if a.cmd == "reset":
        reset(a.cash)
        print(f"Simulated account reset with ${a.cash:,.2f} cash.")
        return
    if a.cmd == "submit":
        for rec in submit_proposed():
            print(describe(rec))
    elif a.cmd == "process":
        for rec in process():
            print(describe(rec))
    acct = load()
    print(f"Simulated account (local, not a real broker): cash ${acct['cash']:,.2f} of ${acct['starting_cash']:,.2f} start")
    for sym, p in sorted(acct["positions"].items()):
        cost = sum(l["cost"] for l in p["lots"])
        print(f"  {sym:6} {p['shares']:.6f} sh  cost ${cost:,.2f}")


if __name__ == "__main__":
    main()
