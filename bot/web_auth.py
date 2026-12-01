"""
Password login for the app when it runs on a server (e.g. Oracle Cloud).

Off unless both environment variables are set, so on your PC nothing changes:
  TRADING_APP_PASSWORD_HASH   from: python app.py --hash-password
  TRADING_APP_SECRET          any long random string (signs the login cookie)

With it on, every page and API needs the login cookie; the Trader tools and
Portfolio tabs (PC-only otherwise) open for whoever is logged in. Sessions
last 30 days; change TRADING_APP_SECRET to log every device out. Wrong
passwords are slowed down and an address is locked out for 15 minutes after
8 misses.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie

COOKIE = "trading_app_session"
SESSION_DAYS = 30
ITERATIONS = 600_000
MAX_FAILS = 8
LOCKOUT_S = 15 * 60

_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()


def _hash() -> str:
    return os.getenv("TRADING_APP_PASSWORD_HASH", "").strip()


def _secret() -> bytes:
    return os.getenv("TRADING_APP_SECRET", "").strip().encode()


def enabled() -> bool:
    return bool(_hash() and _secret())


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"


def verify_password(password: str) -> bool:
    try:
        algo, iterations, salt, digest = _hash().split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations)).hex()
    return hmac.compare_digest(got, digest)


def make_token(now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_DAYS * 86400)
    sig = hmac.new(_secret(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def token_valid(token: str | None, now: float | None = None) -> bool:
    if not token or "." not in token:
        return False
    expires, sig = token.split(".", 1)
    want = hmac.new(_secret(), expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, want) and expires.isdigit() and int(expires) > (now or time.time())


def cookie_token(cookie_header: str | None) -> str | None:
    jar = SimpleCookie()
    try:
        jar.load(cookie_header or "")
    except Exception:  # noqa: BLE001
        return None
    morsel = jar.get(COOKIE)
    return morsel.value if morsel else None


def set_cookie(token: str, secure: bool) -> str:
    flags = f"Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_DAYS * 86400}"
    return f"{COOKIE}={token}; {flags}" + ("; Secure" if secure else "")


def clear_cookie(secure: bool) -> str:
    return f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" + ("; Secure" if secure else "")


def locked_out(ip: str, now: float | None = None) -> bool:
    now = now or time.time()
    with _fails_lock:
        recent = [t for t in _fails.get(ip, []) if now - t < LOCKOUT_S]
        _fails[ip] = recent
        return len(recent) >= MAX_FAILS


def note_failure(ip: str) -> None:
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())
    time.sleep(1.0)  # slow down guessing


def note_success(ip: str) -> None:
    with _fails_lock:
        _fails.pop(ip, None)


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Trading App Login</title>
<style>
  :root { --bg:#0f1115; --panel:#161a21; --ink:#e8eaed; --muted:#9aa0a6; --line:#262b33; --accent:#3ddc97; --bad:#ff6b6b; }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--ink);
         font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; padding:16px; }
  form { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:24px; width:100%; max-width:340px; }
  h1 { font-size:19px; margin:0 0 4px; } p { color:var(--muted); margin:0 0 18px; font-size:13.5px; }
  input { width:100%; padding:11px 12px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--ink); font:inherit; }
  input:focus { outline:2px solid var(--accent); outline-offset:-1px; }
  button { width:100%; margin-top:12px; padding:11px; border:0; border-radius:8px; background:var(--accent); color:#08130e; font:inherit; font-weight:700; cursor:pointer; }
  .err { color:var(--bad); font-size:13.5px; margin-top:10px; min-height:1em; }
</style></head>
<body><form method="post" action="/login">
  <h1>Trading App</h1><p>Paper trading only. Enter your password.</p>
  <input type="password" name="password" autocomplete="current-password" autofocus required aria-label="Password">
  <button type="submit">Log in</button>
  <div class="err">__ERROR__</div>
</form></body></html>"""


def login_page(error: str = "") -> bytes:
    safe = error.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return LOGIN_HTML.replace("__ERROR__", safe).encode("utf-8")
