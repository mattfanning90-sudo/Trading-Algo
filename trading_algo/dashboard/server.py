"""Zero-dependency dashboard web server (Python stdlib only).

Serves the terminal SPA at / and the live data under /api/*. No Flask/FastAPI —
keeps the project's "no heavy frameworks" rule and runs fully offline. As the
website (``site=True``, `website.py`) it serves the home screen at / instead and
the terminal at /classic.

Routes
    /api/home               the home screen (only when a builder is wired)
    /api/summary|positions|marks/<KEY>   the book screens (only when wired)
    /api/state              legacy: snapshot of the server's bound account
    /api/meta               config: accounts, strategy params, fees, schedule
    /api/overview           all paper books rolled up (offline-safe)
    /api/account/<KEY>      one book — equity or FX, by display key
    /api/backtest/<KEY>     cached backtest results for that book's kind
    /api/swarm/<KEY>        FX books: bred population, gate verdict, roster
    /healthz                liveness: 200 "ok", touches no database or market data

    /login, /logout         Matt's sign-in (POST /login is the one write accepted)
    /runs, /api/runs[/<id>/log]   scheduled-run history, signed-in only

Read-only: every method except GET/HEAD is 405 (bar POST /login). No request input is ever echoed
in a response body, and a last-resort net withholds any dynamic response that
contains the value of a secret-looking environment variable.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import (api, auth, backtest_store, fx_api, meta, overview, price_cache,
               registry, swarm)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def _debug_enabled() -> bool:
    """Debug-only opt-in that echoes real exception detail back to the client.
    Off by default so 500s never leak internals over the wire."""
    return os.environ.get("DASHBOARD_DEBUG", "").strip().lower() in (
        "1", "true", "yes", "on")


def _is_loopback(host: str) -> bool:
    """True if `host` only reaches this machine (localhost / 127.0.0.0/8 / ::1)."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def warn_if_public_bind(host: str) -> str | None:
    """The dashboard is read-only but UNAUTHENTICATED (it exposes positions,
    equity and P&L). It is intended for localhost only. If asked to bind to a
    non-loopback interface, print a clear warning to stderr and return it (so
    callers/tests can see it); return None for a loopback bind."""
    if _is_loopback(host):
        return None
    msg = (f"WARNING: binding to non-loopback host '{host}'. The read-only "
           f"dashboard (positions, equity and P&L) will be exposed "
           f"UNAUTHENTICATED to anyone who can reach this address. It is "
           f"intended for localhost (127.0.0.1) only.")
    print(msg, file=sys.stderr)
    return msg


# Env-var names whose values must never appear in a response body.
_SECRET_NAME = re.compile(r"SECRET|TOKEN|PASSWORD|DATABASE_URL|API_KEY|WEBHOOK")
_MIN_SECRET_LEN = 12
_READ_ONLY = ("GET", "HEAD")      # the one place that says which methods are served


def _leaked_secret(body: bytes) -> str | None:
    """Name of the first secret-looking env var whose value occurs in `body`
    (values under 12 chars are ignored), as-is or JSON-escaped (a run log holding
    a secret with a quote, backslash or accented letter is escaped in the JSON).
    Last-resort net: real responses never contain one. Returns the NAME only."""
    for name, value in os.environ.items():
        if len(value) >= _MIN_SECRET_LEN and _SECRET_NAME.search(name):
            if (value.encode() in body
                    or json.dumps(value)[1:-1].encode() in body):
                return name
    return None


def _db_unreachable(exc: BaseException) -> bool:
    """True if `exc` means Postgres could not be reached. pg_store (and so
    psycopg) is imported only in Postgres mode; file mode never needs it."""
    from .. import storage
    if not storage.using_postgres():
        return False
    from .. import pg_store
    return pg_store.is_unreachable(exc)


def _peek_db():
    """The shared connection a request starts with (None in file mode)."""
    from .. import storage
    if not storage.using_postgres():
        return None
    from .. import pg_store
    return pg_store.peek_shared()


def _reset_db(seen) -> None:
    """Reset the shared connection, unless another thread already replaced the
    one this request saw fail."""
    from .. import pg_store
    pg_store.reset_shared(seen)


_LOGIN_BODY_MAX = 4096
_RUN_LOG_PATH = re.compile(r"^/api/runs/([0-9]{1,18})/log$")
_PRIVATE_PAGES = frozenset({"login.html", "runs.html"})   # reached by /login, /runs only


def _json_default(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"not JSON serialisable: {type(obj).__name__}")


def _load_runs() -> list[dict]:
    """Recent scheduled runs (no logs). Imported lazily: Postgres mode only."""
    from .. import pg_store
    from ..worker import history
    return history.recent_runs(pg_store.shared())


def _load_log(run_id: int) -> str | None:
    from .. import pg_store
    from ..worker import history
    return history.run_log(pg_store.shared(), run_id)


_CTYPES = {".html": "text/html", ".css": "text/css",
           ".js": "application/javascript", ".json": "application/json",
           ".svg": "image/svg+xml", ".ico": "image/x-icon",
           ".woff2": "font/woff2", ".woff": "font/woff"}


def _regime_hint(snapshot: dict) -> str | None:
    """'ASX RISK-OFF' style chip for the overview card, from a fresh snapshot."""
    off = [s["key"] for s in snapshot.get("sleeves", []) if s.get("regime") == "RISK_OFF"]
    if not off:
        return None
    return f"{off[0]} RISK-OFF" if len(off) == 1 else f"{len(off)} SLEEVES RISK-OFF"


class _Server(ThreadingHTTPServer):
    """A deeper accept queue than the stdlib's 5: a burst of visitors (or one
    scanner) must not get connections reset. It must be a class attribute, since
    ``server_activate`` reads it during ``__init__``."""
    request_queue_size = 128


def make_handler(account: str, synthetic: bool, home=None, books=None, site: bool = False):
    regime_hints: dict[str, str] = {}      # account -> chip, shared across requests

    class Handler(BaseHTTPRequestHandler):
        timeout = 30        # a slow or idle client cannot hold a thread forever

        def _send(self, code: int, body: bytes, ctype: str,
                  dynamic: bool = True) -> None:
            # Static files are git-tracked and cannot hold a runtime secret, so
            # the net covers dynamic responses only.
            leaked = _leaked_secret(body) if dynamic else None
            if leaked:
                print(f"[dashboard] response withheld: it contained the value "
                      f"of ${leaked}", file=sys.stderr)
                code, ctype = 500, "application/json; charset=utf-8"
                body = json.dumps({"error": "response withheld"}).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, default=_json_default).encode(),
                       "application/json; charset=utf-8")

        def _redirect(self, location: str, cookie: str | None = None) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _not_found(self) -> None:
            self._send(404, b"not found", "text/plain; charset=utf-8", dynamic=False)

        def _signed_in(self) -> bool:
            token = auth.cookie_from(self.headers.get("Cookie"))
            return auth.token_ok(token, time.time())

        def _owner_gate(self, path: str) -> bool:
            """True when the request was answered here (refused). Owner pages are
            invisible (404) when login is not configured."""
            if not auth.configured():
                self._not_found()
                return True
            if self._signed_in():
                return False
            if path.startswith("/api/"):
                self._json(401, {"error": "sign in to see this"})
            else:
                self._redirect("/login")
            return True

        def _api(self, path: str) -> None:
            """Serve an API path. A dropped database connection resets the shared
            connection and retries once; a second failure is a clean 503."""
            seen = _peek_db()
            try:
                try:
                    self._api_once(path)
                except Exception as exc:
                    if not _db_unreachable(exc):
                        raise
                    _reset_db(seen)
                    self._api_once(path)
            except Exception as exc:
                if not _db_unreachable(exc):
                    raise
                print(f"[dashboard] database unreachable for {path!r}: {exc!r}",
                      file=sys.stderr)
                self._json(503, {"error": "the database is unavailable — "
                                          "try again shortly"})

        def _api_once(self, path: str) -> None:
            try:
                if path == "/api/runs":
                    from ..worker.history import MAX_DELAY_MIN
                    self._json(200, {"runs": [
                        dict(r, late=(not r["manual"]) and r["delay_minutes"] > MAX_DELAY_MIN)
                        for r in _load_runs()]})
                elif path.startswith(auth.OWNER_PREFIX):
                    m = _RUN_LOG_PATH.match(path)
                    run_id = int(m.group(1)) if m else 0
                    log = _load_log(run_id) if run_id > 0 else None
                    if log is None:
                        self._json(404, {"error": "no such run"})
                    else:
                        self._json(200, {"log": log})
                elif path == "/api/home":
                    if home is None:
                        self._json(404, {"error": "home screen not enabled"})
                    else:
                        query = parse_qs(urlsplit(self.path).query)
                        self._json(200, home(sync_now=query.get("sync") == ["1"]))
                elif path.startswith(("/api/summary/", "/api/positions/", "/api/marks/")):
                    self._book_api(path)
                elif path == "/api/state":
                    self._json(200, self._equity(account))
                elif path == "/api/meta":
                    self._json(200, meta.build_meta())
                elif path == "/api/overview":
                    self._json(200, overview.build_overview(regime_hints))
                elif path.startswith("/api/account/"):
                    key = path[len("/api/account/"):]
                    entry = registry.resolve(key)
                    if entry is None:
                        self._json(404, {"error": "no such account"})
                        return
                    if entry["kind"] == "fx":
                        self._json(200, fx_api.build_fx_snapshot(entry["account"]))
                    else:
                        self._json(200, self._equity(entry["account"]))
                elif path.startswith("/api/backtest/"):
                    key = path[len("/api/backtest/"):]
                    entry = registry.resolve(key)
                    if entry is None:
                        self._json(404, {"error": "no such account"})
                    else:
                        self._json(200, backtest_store.load_backtest(
                            entry["kind"], entry["account"]))
                elif path.startswith("/api/swarm/"):
                    key = path[len("/api/swarm/"):]
                    entry = registry.resolve(key)
                    if entry is None:
                        self._json(404, {"error": "no such account"})
                    else:
                        self._json(200, swarm.build_swarm(
                            entry["kind"], entry["account"]))
                else:
                    self._json(404, {"error": "unknown endpoint"})
            except FileNotFoundError:
                self._json(404, {"error": "no such account"})
            except price_cache.PriceUnavailable:
                self._json(503, {"error": "prices are temporarily unavailable — "
                                          "try again shortly"})
            except Exception as exc:  # surface, don't crash the server
                if _db_unreachable(exc):
                    raise                  # _api retries once, then answers 503
                # Log the real detail server-side; return a generic message so
                # internal exception text never leaks to the client.
                print(f"[dashboard] error handling {path!r}: {exc!r}",
                      file=sys.stderr)
                traceback.print_exc()
                body = {"error": "internal server error"}
                if _debug_enabled():
                    body["detail"] = repr(exc)
                self._json(500, body)

        def _equity(self, acct: str) -> dict:
            snapshot = api.build_snapshot(acct, synthetic)
            hint = _regime_hint(snapshot)
            if hint:
                regime_hints[acct] = hint
            else:
                regime_hints.pop(acct, None)
            return snapshot

        def _book_api(self, path: str) -> None:
            if books is None:
                self._json(404, {"error": "book screens not enabled"})
                return
            what, _, key = path[len("/api/"):].partition("/")
            out = {"summary": books.summary, "positions": books.positions,
                   "marks": books.marks}[what](unquote(key))
            if out is None:
                self._json(404, {"error": "no such book"})
            else:
                self._json(200, out)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":     # liveness only: no database, no market data
                self._send(200, b"ok", "text/plain; charset=utf-8")
                return

            if auth.is_owner_path(path) and self._owner_gate(path):
                return

            if path in ("/login", "/logout"):
                if not auth.configured():
                    self._not_found()
                elif path == "/logout":
                    self._redirect("/", auth.clear_cookie_header())
                else:
                    self._static("login.html", private_ok=True)
                return

            if path == "/runs":            # signed in: the gate above let it through
                self._static("runs.html", private_ok=True)
                return

            if path.startswith("/api/"):
                self._api(path)
                return

            # static files (path-traversal safe). The website lands on the home
            # screen and keeps the terminal at /classic.
            if path in ("/", ""):
                self._static("home.html" if site else "index.html")
            elif site and path == "/classic":
                self._static("index.html")
            else:
                self._static("home.html" if path == "/home" else path.lstrip("/"))

        def _static(self, rel: str, private_ok: bool = False) -> None:
            full = os.path.normpath(os.path.join(STATIC_DIR, rel))
            static_root = os.path.normpath(STATIC_DIR)
            # Checked AFTER normalising, so "//login.html", "/./login.html" and
            # "/runs.html/" cannot reach a page that has its own gate.
            if (os.path.commonpath([full, static_root]) != static_root
                    or not os.path.isfile(full)
                    or (not private_ok
                        and os.path.relpath(full, static_root) in _PRIVATE_PAGES)):
                self._send(404, b"not found", "text/plain; charset=utf-8",
                           dynamic=False)
                return
            ext = os.path.splitext(full)[1]
            ctype = _CTYPES.get(ext, "application/octet-stream")
            if ext in (".html", ".css", ".js", ".json", ".svg"):
                ctype += "; charset=utf-8"
            with open(full, "rb") as f:
                self._send(200, f.read(), ctype, dynamic=False)

        do_HEAD = do_GET  # noqa: N815

        def _method_not_allowed(self) -> None:
            """The site is read-only: every method outside `_READ_ONLY` is 405
            (/login also takes POST, and says so)."""
            allow = (_READ_ONLY + ("POST",)
                     if self.path.split("?", 1)[0] == "/login" else _READ_ONLY)
            body = json.dumps({"error": "method not allowed"}).encode()
            self.send_response(405)
            self.send_header("Allow", ", ".join(allow))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            """POST /login is the only write the site accepts."""
            if self.path.split("?", 1)[0] != "/login":
                self._method_not_allowed()
            elif not auth.configured():
                self._not_found()
            else:
                self._login()

        def _login(self) -> None:
            """Form login. Fixed-text errors; the submitted value is never echoed."""
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if self.headers.get("Transfer-Encoding") or "Content-Length" not in self.headers:
                self.send_error(411)
                return
            try:
                length = int(self.headers["Content-Length"])
            except ValueError:
                self.send_error(400)
                return
            if length < 0:
                self.send_error(400)
            elif length > _LOGIN_BODY_MAX:
                self.send_error(413)
            elif ctype != "application/x-www-form-urlencoded":
                self.send_error(415)
            else:
                form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"),
                                keep_blank_values=True)
                given = (form.get("password") or [""])[0]
                outcome = auth.check_login(given)
                if outcome == "ok":
                    self._redirect("/runs", auth.cookie_header(auth.make_token(time.time())))
                elif outcome == "busy":
                    self._redirect("/login?busy=1")
                else:
                    self._redirect("/login?failed=1")

        do_PUT = do_DELETE = do_PATCH = _method_not_allowed  # noqa: N815
        do_OPTIONS = do_TRACE = do_CONNECT = _method_not_allowed  # noqa: N815

        def send_error(self, code, message=None, explain=None) -> None:
            """Every protocol-level error (malformed request line, oversized
            header, unknown method...) gets fixed text: the base class would echo
            the request back. Unknown methods arrive as 501; the answer is 405."""
            if code == 501:
                self._method_not_allowed()
                return
            try:
                phrase = HTTPStatus(code).phrase
            except ValueError:
                phrase = "error"
            body = json.dumps({"error": phrase.lower()}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if self.command != "HEAD":
                self.wfile.write(body)

        def log_message(self, *args) -> None:  # keep the console clean
            pass

    return Handler


def create_server(account: str = "main", synthetic: bool = False,
                  host: str = "127.0.0.1", port: int = 8787,
                  public: bool = False, home=None, books=None,
                  site: bool = False) -> ThreadingHTTPServer:
    """Bind and return a (not-yet-serving) server. Pass port=0 for an OS-assigned
    free port (read it back from `.server_address[1]`). Used by the desktop app,
    which serves it on a background thread. A non-loopback host is refused unless
    ``public`` is set, so no caller can expose the site by accident. `home`, if
    given, is the home screen's payload builder, served at /api/home. `books`,
    if given, serves the book screens' /api/summary, /api/positions and /api/marks.
    `site` (the website, see `website.py`) serves the home screen at / and the
    terminal at /classic."""
    if not _is_loopback(host) and not public:
        raise SystemExit(f"Refusing to start on {host}: pass --public to serve "
                         f"this site to the internet on purpose.")
    auth.warn_if_weak()
    return _Server((host, port), make_handler(account, synthetic, home, books, site))


def serve(account: str = "main", synthetic: bool = False,
          host: str = "127.0.0.1", port: int = 8787, public: bool = False,
          home=None, books=None, site: bool = False) -> None:
    httpd = create_server(account, synthetic, host, port, public, home, books, site)
    mode = "synthetic" if synthetic else "live"
    print(f"📊 Dashboard for account '{account}' ({mode}) → http://{host}:{port}")
    print("   Ctrl-C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        httpd.server_close()
