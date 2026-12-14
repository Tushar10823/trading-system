"""
One app for everything: US board, India board and the Trader tools on one page.

  python app.py                      # http://127.0.0.1:8790
  python app.py --us-auto-trade      # also send Alpaca PAPER orders (through trader-risk)
  python app.py --no-us              # India board + tools only

Runs the US scan loop (dashboard.py) and the NSE scan loop (india_dashboard.py)
in one process and serves their existing pages under /us/ and /in/, plus the
Trader Desk (11 Trader skill tools) under /tools/. The boards can be opened
from a phone on the same Wi-Fi; the tools only answer on this PC.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import dashboard as us
import india_dashboard as india
import trader_bridge
import web_auth
from trader_desk.server import CONFIG_DEFAULTS, TOOLS, App, find_action

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent
APP_HTML = ROOT / "static" / "app.html"
DESK_HTML = ROOT / "trader_desk" / "index.html"
SCORECARD_HTML = ROOT / "static" / "scorecard.html"
SWING_HTML = ROOT / "static" / "india_swing.html"
PORTFOLIO_HTML = ROOT / "static" / "portfolio.html"
TUNING_HTML = ROOT / "static" / "tuning.html"
LOOPBACK = {"127.0.0.1", "::1"}

DESK = App(str(trader_bridge.SKILLS_DIR), str(REPO_ROOT))
ENABLED = {"us": True, "in": True}


def relative_api(html: bytes) -> bytes:
    """Point a page's "/api/..." calls at its own prefix (/us/api/..., /in/api/...)."""
    return html.replace(b'"/api/', b'"./api/')


def start_us(interval: int, top: int, auto_trade: bool, qty: int) -> None:
    us.CFG.update({"top": top, "interval": interval, "auto_trade": auto_trade, "paper_book": True, "qty": qty, "once": False})
    us.restore_from_prev()
    with us.LOCK:
        us.STATE["interval_min"] = interval
        us.STATE["watchlist"], us.STATE["added"] = us.load_watchlist()
    threading.Thread(target=us.loop, args=(top, interval), daemon=True).start()
    threading.Thread(target=us.live_pnl_loop, daemon=True).start()


def sim_fill_loop() -> None:
    """Fill the simulated account's waiting orders once NYSE opens (checked every minute)."""
    import sim_broker

    while True:
        try:
            for rec in sim_broker.process():
                print(f"  SIM {sim_broker.describe(rec)}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  SIM fill check failed: {exc}", flush=True)
        time.sleep(60)


TUNING: dict[str, dict[str, Any]] = {m: {"running": False, "error": "", "started_at": ""} for m in ("us", "in")}


def _tuner(market: str):
    import tuner
    import tuner_india

    return tuner if market == "us" else tuner_india


def run_tuning(market: str = "us") -> None:
    """Build a tuning report for one market now, unless one is already being built."""
    st = TUNING[market]
    if st["running"]:
        return
    st.update(running=True, error="", started_at=time.strftime("%Y-%m-%d %H:%M"))
    try:
        _tuner(market).run(log=lambda line: print(f"  TUNING[{market}] {line}", flush=True))
    except Exception as exc:  # noqa: BLE001
        st["error"] = str(exc)
        print(f"  TUNING[{market}] failed: {exc}", flush=True)
    finally:
        st["running"] = False


def tuning_loop(markets: tuple[str, ...]) -> None:
    """Once per trading day, 30 minutes after each market's close, rebuild its tuning report."""
    from datetime import datetime, timedelta

    import nyse_calendar
    from call_scorecard import IST

    while True:
        for market in markets:
            try:
                if market == "us":
                    tz = nyse_calendar.ET
                    now = datetime.now(tz)
                    hours = nyse_calendar.session(now.date())
                    close = datetime.combine(now.date(), hours[1], tz) if hours else None
                else:
                    tz = IST
                    now = datetime.now(tz)
                    close = now.replace(hour=15, minute=30, second=0, microsecond=0) if now.weekday() < 5 else None
                last = _tuner(market).last_report()
                done_today = bool(last) and datetime.fromisoformat(last["generated_at"]).astimezone(tz).date() == now.date()
                if close and not done_today and now >= close + timedelta(minutes=30):
                    run_tuning(market)
            except Exception as exc:  # noqa: BLE001
                print(f"  TUNING[{market}] schedule check failed: {exc}", flush=True)
        time.sleep(600)


SWING = {"running": False, "error": ""}


def _swing_job(kind: str) -> None:
    import india_swing

    SWING["running"], SWING["error"] = kind, ""
    try:
        india_swing.backtest(log=lambda m: print("  " + m, flush=True)) if kind == "backtest" \
            else india_swing.scan(log=lambda m: print(m, flush=True))
    except Exception as exc:  # noqa: BLE001
        SWING["error"] = f"{kind}: {exc}"
        print(f"  SWING {kind} failed: {exc}", flush=True)
    finally:
        SWING["running"] = False


def swing_loop() -> None:
    """India swing book: one scan a trading day at 15:15 IST (fills at that price, like a
    close order), and the walk-forward backtest rebuilt once a week after the close."""
    from datetime import datetime, timedelta

    import india_swing
    from call_scorecard import IST, nse_is_open

    while True:
        try:
            now = datetime.now(IST)
            book = india_swing.load_book()
            if SWING["running"]:
                pass
            elif nse_is_open(now) and (now.hour, now.minute) >= (15, 15) and \
                    not str(book.get("last_scan", "")).startswith(now.strftime("%Y-%m-%d")):
                _swing_job("scan")
            rep = india_swing.last_report()
            old = not rep or datetime.now(IST) - datetime.fromisoformat(rep["generated_at"]).astimezone(IST) > timedelta(days=7)
            if old and not SWING["running"] and now.weekday() < 5 and (now.hour, now.minute) >= (16, 30):
                _swing_job("backtest")
        except Exception as exc:  # noqa: BLE001
            print(f"  SWING schedule check failed: {exc}", flush=True)
        time.sleep(120)


def start_india(interval: int) -> None:
    symbols = india.session_watchlist()
    india.restore_from_prev()
    with india.LOCK:
        india.STATE["interval_min"] = interval
        india.STATE["watchlist"] = symbols
    try:
        from india_paper import flatten_after_hours_leftovers

        for line in flatten_after_hours_leftovers():
            print(f"  NSE leftover flattened: {line}")
    except Exception as exc:  # noqa: BLE001
        print(f"Could not flatten NSE after-hours leftovers: {exc}")
    threading.Thread(target=india.loop, args=(symbols, interval), daemon=True).start()
    threading.Thread(target=india._live_marks, daemon=True).start()
    threading.Thread(target=swing_loop, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        if "/api/" not in (args[0] if args else ""):
            super().log_message(fmt, *args)

    def _send(self, code: int, body: bytes | dict | list, content_type: str = "application/json; charset=utf-8") -> None:
        if not isinstance(body, bytes):
            body = json.dumps(body, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "") == "https"

    def _client_ip(self) -> str:
        # Behind Caddy on this machine, the real address is in X-Forwarded-For.
        if self.client_address[0] in LOOPBACK and self.headers.get("X-Forwarded-For"):
            return self.headers["X-Forwarded-For"].split(",")[0].strip()
        return self.client_address[0]

    def _redirect(self, to: str, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _logged_in(self) -> bool:
        return not web_auth.enabled() or web_auth.token_valid(web_auth.cookie_token(self.headers.get("Cookie")))

    def _gate(self, path: str) -> bool:
        """With the server login on, everything but the login page needs the session cookie."""
        if self._logged_in():
            return True
        if "/api/" in path or self.command == "POST":
            self._send(401, {"error": "Log in again: http(s)://<this server>/login"})
        else:
            self._redirect("/login")
        return False

    def _tools_allowed(self) -> bool:
        # Logged-in users on the server may use them; otherwise they only answer on this PC.
        if web_auth.enabled():
            return True
        # Trader tools run programs and write files: this PC only, and only via its own address.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if self.client_address[0] in LOOPBACK and host in ("127.0.0.1", "localhost"):
            return True
        self._send(403, {"error": "Trader tools only work on the PC running the app (http://127.0.0.1)."})
        return False

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        if path == "/login" and web_auth.enabled():
            if self._logged_in():
                return self._redirect("/")
            return self._send(200, web_auth.login_page(), "text/html; charset=utf-8")
        if path == "/logout":
            return self._redirect("/login" if web_auth.enabled() else "/", web_auth.clear_cookie(self._https()))
        if not self._gate(path):
            return
        if path in ("/", "/index.html"):
            return self._send(200, APP_HTML.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/apps":
            return self._send(200, {"us": ENABLED["us"], "in": ENABLED["in"], "auth": web_auth.enabled(),
                                    "tools": web_auth.enabled() or self.client_address[0] in LOOPBACK})

        if path.startswith("/us/") and ENABLED["us"]:
            sub = path[len("/us"):]
            if sub in ("/", "/index.html"):
                return self._send(200, relative_api(us.HTML_FILE.read_bytes()), "text/html; charset=utf-8")
            if sub == "/api/state":
                return self._send(200, us.public_state())
            if sub == "/api/paper":
                from internal_paper import refresh_mtm

                return self._send(200, refresh_mtm({}))
            if sub == "/api/scorecard":
                import call_scorecard

                return self._send(200, call_scorecard.summary())
            if sub in ("/scorecard", "/scorecard/"):
                return self._send(200, SCORECARD_HTML.read_bytes(), "text/html; charset=utf-8")

        if path.startswith("/in/") and ENABLED["in"]:
            sub = path[len("/in"):]
            if sub in ("/", "/index.html"):
                return self._send(200, relative_api(india.HTML_FILE.read_bytes()), "text/html; charset=utf-8")
            if sub in ("/api/state", "/state.json"):
                return self._send(200, india.public_state())
            if sub == "/api/paper":
                from india_paper import refresh_mtm

                return self._send(200, refresh_mtm({}))
            if sub == "/api/scorecard":
                from call_scorecard import INDIA

                return self._send(200, INDIA.summary())
            if sub == "/api/pnl":
                from india_paper import pnl_history

                return self._send(200, pnl_history())
            if sub in ("/scorecard", "/scorecard/"):
                return self._send(200, SCORECARD_HTML.read_bytes(), "text/html; charset=utf-8")
            if sub in ("/swing", "/swing/"):
                return self._send(200, SWING_HTML.read_bytes(), "text/html; charset=utf-8")
            if sub == "/api/swing":
                import india_swing

                rep = india_swing.last_report() or {}
                return self._send(200, {"book": india_swing.public_book(), "job": SWING,
                                        "report": {k: rep.get(k) for k in ("generated_ist", "train_period", "test_period",
                                                                           "settings_tried", "positive_on_both", "verdict", "current",
                                                                           "cost_pct_per_side", "symbols", "top")},
                                        "portfolio": rep.get("portfolio")})

        if path.startswith("/portfolio/"):
            # Account balances and holdings: this PC only, like the tools.
            if not self._tools_allowed():
                return
            sub = path[len("/portfolio"):]
            if sub in ("/", "/index.html"):
                return self._send(200, PORTFOLIO_HTML.read_bytes(), "text/html; charset=utf-8")
            if sub == "/api/snapshot":
                import portfolio_sync

                source = parse_qs(url.query).get("source", [portfolio_sync.PRIMARY])[0]
                if source not in portfolio_sync.SOURCES:
                    return self._send(400, {"error": "unknown source"})
                return self._send(200, portfolio_sync.last_snapshot(source) or {})

        if path.startswith("/tuning/"):
            if not self._tools_allowed():
                return
            sub = path[len("/tuning"):]
            if sub in ("/", "/index.html"):
                return self._send(200, TUNING_HTML.read_bytes(), "text/html; charset=utf-8")
            if sub == "/api/report":
                import tuning

                market = parse_qs(url.query).get("market", ["us"])[0]
                if market not in TUNING:
                    return self._send(400, {"error": "unknown market"})
                return self._send(200, {"market": market, "report": _tuner(market).last_report(),
                                        "approved": tuning.approved_info(market), "defaults": tuning.defaults(market),
                                        "status": TUNING[market], "markets": {"us": ENABLED["us"], "in": ENABLED["in"]}})

        if path.startswith("/tools/"):
            if not self._tools_allowed():
                return
            sub = path[len("/tools"):]
            if sub in ("/", "/index.html"):
                return self._send(200, relative_api(DESK_HTML.read_bytes()), "text/html; charset=utf-8")
            if sub == "/api/tools":
                installed = {t["id"]: (Path(DESK.skills) / t["script"]).is_file() for t in TOOLS}
                return self._send(200, {"tools": TOOLS, "skills": DESK.skills, "data": DESK.data, "installed": installed})
            if sub == "/api/config":
                cfg = dict(CONFIG_DEFAULTS)
                cfg.update(DESK.read_config())
                return self._send(200, cfg)
            if sub == "/api/files":
                return self._send(200, {"files": DESK.files()})
            if sub == "/api/file":
                try:
                    rel = parse_qs(url.query).get("path", [""])[0]
                    return self._send(200, {"path": rel, "text": DESK.read_file(rel)})
                except ValueError as exc:
                    return self._send(404, {"error": str(exc)})

        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/login" and web_auth.enabled():
            ip = self._client_ip()
            if web_auth.locked_out(ip):
                return self._send(429, web_auth.login_page("Too many wrong tries. Wait 15 minutes."), "text/html; charset=utf-8")
            n = int(self.headers.get("Content-Length") or 0)
            form = parse_qs(self.rfile.read(min(n, 4096)).decode("utf-8", "replace"))
            if web_auth.verify_password((form.get("password") or [""])[0]):
                web_auth.note_success(ip)
                return self._redirect("/", web_auth.set_cookie(web_auth.make_token(), self._https()))
            web_auth.note_failure(ip)
            return self._send(401, web_auth.login_page("Wrong password."), "text/html; charset=utf-8")
        if not self._gate(path):
            return
        if path == "/us/api/scan" and ENABLED["us"]:
            us.WAKE.set()
            return self._send(200, {"ok": True})
        if path == "/in/api/scan" and ENABLED["in"]:
            india.WAKE.set()
            return self._send(200, {"ok": True})
        if path in ("/in/api/swing/scan", "/in/api/swing/backtest") and ENABLED["in"]:
            if not self._tools_allowed():
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, {"error": "JSON only"})
            if SWING["running"]:
                return self._send(409, {"error": f"{SWING['running']} already running"})
            threading.Thread(target=_swing_job, args=(path.rsplit("/", 1)[1],), daemon=True).start()
            return self._send(200, {"ok": True})

        if path in ("/tuning/api/run", "/tuning/api/approve", "/tuning/api/revert"):
            if not self._tools_allowed():
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, {"error": "JSON only"})
            import tuning

            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 10_000)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad JSON"})
            market = body.get("market", "us")
            if market not in TUNING:
                return self._send(400, {"error": "unknown market"})
            if path.endswith("/run"):
                if TUNING[market]["running"]:
                    return self._send(409, {"error": "A tuning report is already being built."})
                threading.Thread(target=run_tuning, args=(market,), daemon=True).start()
                return self._send(200, {"ok": True, "status": "started"})
            if path.endswith("/revert"):
                tuning.revert(market)
                return self._send(200, {"ok": True, "approved": None})
            report = _tuner(market).last_report()
            suggested = (report or {}).get("suggested")
            if not suggested or not (report.get("verdict") or {}).get("adopt"):
                return self._send(409, {"error": "The latest report does not recommend a change, so there is nothing to approve."})
            doc = tuning.approve(suggested["params"], note=f"from the tuning report of {report['generated_ist']}", market=market)
            return self._send(200, {"ok": True, "approved": doc})

        if path in ("/portfolio/api/refresh", "/portfolio/api/buy-proposed"):
            if not self._tools_allowed():
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, {"error": "JSON only"})
            import portfolio_sync

            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 10_000)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad JSON"})
            source = body.get("source", portfolio_sync.PRIMARY)
            if source not in portfolio_sync.SOURCES:
                return self._send(400, {"error": "unknown source"})
            try:
                if path.endswith("/buy-proposed"):
                    # Local simulated account only: nothing goes to a real broker.
                    import sim_broker

                    results = [sim_broker.describe(r) for r in sim_broker.submit_proposed()]
                    return self._send(200, {"results": results, "snapshot": portfolio_sync.sync("sim")})
                return self._send(200, portfolio_sync.sync(source))
            except Exception as exc:  # noqa: BLE001
                return self._send(502, {"error": f"{portfolio_sync.SOURCES[source]['label']}: {exc}"})

        if path.startswith("/tools/api/"):
            if not self._tools_allowed():
                return
            # A JSON body can't be sent cross-site without a preflight, which this server never answers.
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, {"error": "JSON only"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 100_000)) or b"{}")
                if path == "/tools/api/run":
                    tool, action = find_action(body.get("tool"), body.get("action"))
                    if not action:
                        return self._send(404, {"error": "unknown tool"})
                    return self._send(200, DESK.run(tool, action, body.get("values") or {}))
                if path == "/tools/api/config":
                    return self._send(200, DESK.write_config(body))
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})

        self._send(404, b"not found", "text/plain")


def main() -> None:
    p = argparse.ArgumentParser(description="US board + India board + Trader tools in one app")
    p.add_argument("--port", type=int, default=8790)
    p.add_argument("--host", default="0.0.0.0", help="0.0.0.0 lets a phone on the same Wi-Fi open the boards")
    p.add_argument("--interval", type=int, default=30, help="Minutes between scans (both boards)")
    p.add_argument("--top", type=int, default=10, help="US heat names to scan besides the watchlist")
    p.add_argument("--us-auto-trade", action="store_true",
                   help="Also send Alpaca PAPER orders on new US Buy/Sell (checked by trader-risk)")
    p.add_argument("--qty", type=int, default=10, help="US paper shares per new Buy/Sell")
    p.add_argument("--no-us", action="store_true", help="Skip the US board")
    p.add_argument("--no-india", action="store_true", help="Skip the India board")
    p.add_argument("--hash-password", action="store_true",
                   help="Ask for a password and print TRADING_APP_PASSWORD_HASH for the server login, then exit")
    args = p.parse_args()

    if args.hash_password:
        import getpass

        first = getpass.getpass("New app password: ")
        if len(first) < 10:
            raise SystemExit("Use at least 10 characters.")
        if getpass.getpass("Same password again: ") != first:
            raise SystemExit("The two passwords differ.")
        print(web_auth.hash_password(first))
        return

    interval = max(1, args.interval)
    ENABLED["us"], ENABLED["in"] = not args.no_us, not args.no_india
    if ENABLED["us"]:
        start_us(interval, max(1, args.top), args.us_auto_trade, max(1, args.qty))
    if ENABLED["in"]:
        start_india(interval)
    threading.Thread(target=sim_fill_loop, daemon=True).start()
    markets = tuple(m for m in ("us", "in") if ENABLED[m])
    if markets:
        threading.Thread(target=tuning_loop, args=(markets,), daemon=True).start()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Trading app on this PC: http://127.0.0.1:{args.port}")
    print(f"Login: {'ON (server mode)' if web_auth.enabled() else 'off (PC mode: tools and portfolio on this PC only)'}")
    lan = us._lan_ip()
    if lan and args.host != "127.0.0.1":
        print(f"Boards on your phone (same Wi-Fi): http://{lan}:{args.port}")
    print(f"US board: {'on' if ENABLED['us'] else 'off'}"
          f"{' + Alpaca PAPER orders via trader-risk' if ENABLED['us'] and args.us_auto_trade else ''}"
          f" · India board: {'on' if ENABLED['in'] else 'off'} · scans every {interval} min")
    print("Keep this PC awake. Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
