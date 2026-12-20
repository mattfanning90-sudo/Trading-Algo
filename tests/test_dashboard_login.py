"""Matt's sign-in and the Runs page (Task 15): visitors stay open, the Runs page
and its JSON need a signed cookie, and POST /login is the one write accepted."""
import http.client
import json
import os
import socket
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlencode

import pytest

import trading_algo.paper_trade as pt
from trading_algo.dashboard import auth, price_cache, server

PASSWORD = "correct-horse-battery-staple"      # 28 chars  # pragma: allowlist secret
SECRET = "session-signing-key-for-tests"  # pragma: allowlist secret
T0 = datetime(2026, 11, 17, 0, 7, tzinfo=UTC)
ROWS = [
    {"id": 2, "job": "daytrader", "slot": T0, "started_at": T0, "finished_at": T0,
     "delay_minutes": 0.2, "status": "ok", "verdict": "pass", "manual": False},
    {"id": 1, "job": "momentum", "slot": T0, "started_at": T0, "finished_at": None,
     "delay_minutes": 30.0, "status": "failed", "verdict": None, "manual": False},
]
LOGS = {1: "boot\n<script>alert(1)</script>\n", 2: "fine"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    price_cache.clear()
    yield
    price_cache.clear()


def _start():
    httpd = server.create_server("loginacct", synthetic=True, port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def req(httpd, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=30)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        conn.close()


def login(httpd, password):
    return req(httpd, "POST", "/login", urlencode({"password": password}),
               {"Content-Type": "application/x-www-form-urlencoded"})


def cookie_of(headers):
    return headers["Set-Cookie"].split(";", 1)[0]


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    monkeypatch.setattr(auth, "WRONG_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(server, "_load_runs", lambda: list(ROWS))
    monkeypatch.setattr(server, "_load_log", lambda run_id: LOGS.get(run_id))
    pt.init_account("loginacct", capital=300_000, synthetic=True)
    pt.run_daily("loginacct", synthetic=True)
    httpd = _start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def signed_in(site):
    status, headers, _ = login(site, PASSWORD)
    assert status == 303
    return {"Cookie": cookie_of(headers)}


def test_visitor_pages_stay_open(site):
    for path in ("/", "/api/overview"):
        assert req(site, "GET", path)[0] == 200, path


def test_runs_page_needs_sign_in(site):
    status, headers, _ = req(site, "GET", "/runs")
    assert status == 303 and headers["Location"] == "/login"
    status, _, body = req(site, "GET", "/api/runs")
    assert status == 401 and json.loads(body) == {"error": "sign in to see this"}
    assert req(site, "GET", "/api/runs/1/log")[0] == 401


def test_wrong_password_gets_no_cookie(site):
    status, headers, body = login(site, "not the password")
    assert status == 303 and headers["Location"] == "/login?failed=1"
    assert "Set-Cookie" not in headers
    assert b"not the password" not in body


def test_right_password_sets_a_secure_cookie_and_opens_runs(site):
    status, headers, _ = login(site, PASSWORD)
    assert status == 303 and headers["Location"] == "/runs"
    cookie = headers["Set-Cookie"]
    for flag in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/", "Max-Age=2592000"):
        assert flag in cookie
    h = {"Cookie": cookie_of(headers)}
    status, _, body = req(site, "GET", "/api/runs", headers=h)
    data = json.loads(body)
    assert status == 200 and len(data["runs"]) == 2
    assert data["runs"][0]["slot"] == T0.isoformat()          # ISO times
    assert req(site, "GET", "/runs", headers=h)[0] == 200


def test_expired_or_forged_token_is_refused(monkeypatch):
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    now = 1_000_000.0
    good = auth.make_token(now)
    assert auth.token_ok(good, now + 10)
    assert not auth.token_ok(good, now + auth.SESSION_SECONDS + 1)      # expired
    expiry, sig = good.split(".")
    assert not auth.token_ok(f"{int(expiry) + 999}.{sig}", now + 10)    # tampered expiry
    assert not auth.token_ok(f"{expiry}.{'0' * len(sig)}", now + 10)    # forged signature
    for bad in (None, "", "garbage", "1.2.3", "abc.def"):
        assert not auth.token_ok(bad, now)


def test_rotating_password_invalidates_sessions(monkeypatch):
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    token = auth.make_token(1_000.0)
    assert auth.token_ok(token, 1_001.0)
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD + "-rotated")
    assert not auth.token_ok(token, 1_001.0)
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", SECRET + "-rotated")
    assert not auth.token_ok(token, 1_001.0)


def test_logout_clears_the_cookie(site):
    status, headers, _ = req(site, "GET", "/logout")
    assert status == 303 and headers["Location"] == "/"
    assert "Max-Age=0" in headers["Set-Cookie"] and "ta_session=;" in headers["Set-Cookie"]


def test_runs_page_absent_when_login_not_configured(site, monkeypatch):
    monkeypatch.delenv("SITE_PASSWORD")
    monkeypatch.delenv("SESSION_SECRET")
    for path in ("/runs", "/api/runs", "/api/runs/1/log", "/login", "/logout"):
        assert req(site, "GET", path)[0] == 404, path
    assert login(site, PASSWORD)[0] == 404
    assert req(site, "GET", "/")[0] == 200


def test_post_to_anything_but_login_is_405(site):
    for path in ("/", "/runs", "/api/runs", "/api/overview", "/logout"):
        status, headers, _ = req(site, "POST", path, "x=1")
        assert status == 405 and headers["Allow"] == "GET, HEAD", path
    assert req(site, "PUT", "/login", "x=1")[0] == 405


# --- log route ---------------------------------------------------------------

def test_log_route_returns_the_log_as_json_text(site):
    h = signed_in(site)
    status, headers, body = req(site, "GET", "/api/runs/1/log", headers=h)
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    assert json.loads(body) == {"log": LOGS[1]}       # <script> stays inert text


def test_log_route_rejects_bad_ids_and_missing_runs(site):
    h = signed_in(site)
    for path in ("/api/runs/0/log", "/api/runs/-1/log", "/api/runs/abc/log",
                 "/api/runs/1.5/log", "/api/runs//log", "/api/runs/1",
                 "/api/runs/" + "9" * 40 + "/log", "/api/runs/1/log/x"):
        status, _, body = req(site, "GET", path, headers=h)
        assert status == 404, path
        assert json.loads(body).get("error"), path
    status, _, body = req(site, "GET", "/api/runs/99/log", headers=h)
    assert status == 404 and b"99" not in body


# --- password guessing -------------------------------------------------------

def test_wrong_guesses_are_serialised(site, monkeypatch):
    monkeypatch.setattr(auth, "WRONG_PAUSE_SECONDS", 0.1)
    n = 4          # under the listen backlog (5), so no connection is reset
    results = []
    threads = [threading.Thread(target=lambda: results.append(login(site, "nope")[0]))
               for _ in range(n)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - t0
    assert results == [303] * n
    assert elapsed >= n * 0.1 * 0.9, elapsed         # one guess at a time, globally


def test_password_check_uses_compare_digest(monkeypatch):
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    assert auth.password_ok(PASSWORD)
    assert not auth.password_ok(PASSWORD + "x")
    assert not auth.password_ok("pässword")           # non-ASCII must not raise
    import inspect
    assert "compare_digest" in inspect.getsource(auth)


def test_weak_password_disables_login_and_warns(site, monkeypatch, capsys):
    monkeypatch.setenv("SITE_PASSWORD", "short-pw-15char")      # 15 chars
    assert not auth.configured()
    httpd = server.create_server("loginacct", synthetic=True, port=0)
    httpd.server_close()
    err = capsys.readouterr().err
    assert ("SITE_PASSWORD is shorter than 16 characters — the Runs page is "
            "disabled until it is longer") in err
    for path in ("/runs", "/api/runs", "/login"):
        assert req(site, "GET", path)[0] == 404, path
    assert login(site, "short-pw-15char")[0] == 404
    assert req(site, "GET", "/api/overview")[0] == 200         # visitors unaffected
    monkeypatch.setenv("SITE_PASSWORD", "x" * 16)
    assert auth.configured()


def test_no_warning_when_unset_or_long_enough(monkeypatch, capsys):
    monkeypatch.delenv("SITE_PASSWORD", raising=False)
    auth.warn_if_weak()
    monkeypatch.setenv("SITE_PASSWORD", PASSWORD)
    auth.warn_if_weak()
    assert capsys.readouterr().err == ""


# --- login body parsing ------------------------------------------------------

def test_login_body_limits(site):
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    big = urlencode({"password": "a" * 5000})
    assert req(site, "POST", "/login", big, form)[0] == 413
    assert req(site, "POST", "/login", "password=x",
               {"Content-Type": "application/json"})[0] == 415
    assert req(site, "POST", "/login", "password=x", {})[0] == 415


def test_login_refuses_chunked_and_missing_length(site):
    port = site.server_address[1]
    for head in (b"Transfer-Encoding: chunked\r\n", b""):
        with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
            s.sendall(b"POST /login HTTP/1.1\r\nHost: x\r\n"
                      b"Content-Type: application/x-www-form-urlencoded\r\n" + head
                      + b"\r\n5\r\npassw\r\n0\r\n\r\n")
            data = s.recv(4096)
        assert data.startswith(b"HTTP/1.0 411") or data.startswith(b"HTTP/1.1 411"), data


def test_login_never_echoes_the_submitted_value(site):
    secret_try = "echo-canary-value-12345"  # pragma: allowlist secret
    for pw in (secret_try, PASSWORD):
        status, headers, body = login(site, pw)
        assert secret_try.encode() not in body
        assert secret_try not in json.dumps(headers)
    assert req(site, "POST", "/login", "password=" + secret_try + "&" + "a" * 6000,
               {"Content-Type": "application/x-www-form-urlencoded"})[0] == 413


# --- pages -------------------------------------------------------------------

def _static(name):
    with open(os.path.join(server.STATIC_DIR, name), encoding="utf-8") as f:
        return f.read()


def test_runs_page_never_uses_innerhtml():
    src = _static("runs.html")
    for banned in ("innerHTML", "insertAdjacentHTML", "document.write", "outerHTML"):
        assert banned not in src, banned
    assert "textContent" in src
    assert "innerHTML" not in _static("login.html")


def test_runs_page_words_and_login_copy():
    runs = _static("runs.html")
    for word in ("On time", "Late", "Failed", "Interrupted", "Running", "Passed",
                 "Problem found", "Not checked", "Late by", "Due", "Started",
                 "Result", "Audit", "Job", "Monthly reports", "All runs"):
        assert word in runs, word
    login_src = _static("login.html")
    for text in ("Momentum — sign in", "Password", "Sign in",
                 "That password didn't match. Try again."):
        assert text in login_src, text
    assert "http://" not in login_src and "https://" not in login_src


def test_the_pages_are_served_and_the_footer_link_is_on_index(site):
    h = signed_in(site)
    assert req(site, "GET", "/login")[0] == 200
    assert b"Momentum" in req(site, "GET", "/login")[2]
    assert b"Late by" in req(site, "GET", "/runs", headers=h)[2]
    assert b'href="/login"' in req(site, "GET", "/")[2]


def test_secret_net_does_not_fire_on_login_or_runs(site):
    h = signed_in(site)
    for path in ("/login", "/runs", "/api/runs", "/api/runs/1/log", "/logout"):
        status, _, body = req(site, "GET", path, headers=h)
        assert status in (200, 303), (path, status)
        assert b"response withheld" not in body


# --- fix round 1 -------------------------------------------------------------

def test_a_busy_lock_gives_a_quick_busy_redirect_and_no_cookie(site, monkeypatch):
    monkeypatch.setattr(auth, "LOCK_WAIT_SECONDS", 0.05)
    held = threading.Event()
    release = threading.Event()

    def hold():
        with auth._CHECK_LOCK:
            held.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    assert held.wait(5)
    try:
        t0 = time.monotonic()
        status, headers, _ = login(site, PASSWORD)          # the RIGHT password
        elapsed = time.monotonic() - t0
    finally:
        release.set()
        t.join()
    assert status == 303 and headers["Location"] == "/login?busy=1"
    assert "Set-Cookie" not in headers
    assert elapsed < 2.0, elapsed
    assert login(site, PASSWORD)[1]["Location"] == "/runs"   # works again once free


def test_a_flood_of_wrong_guesses_finishes_in_bounded_time(site, monkeypatch):
    monkeypatch.setattr(auth, "WRONG_PAUSE_SECONDS", 0.2)
    monkeypatch.setattr(auth, "LOCK_WAIT_SECONDS", 0.05)
    n = 12
    results = []
    threads = [threading.Thread(target=lambda: results.append(login(site, "nope")[1]["Location"]))
               for _ in range(n)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - t0
    assert len(results) == n
    assert "/login?busy=1" in results                  # the queue is refused, not held
    assert elapsed < n * 0.2 * 0.5, elapsed            # serial would be n * 0.2


def test_login_page_has_the_busy_message_via_textcontent():
    src = _static("login.html")
    assert "Too many sign-in attempts right now — try again in a minute." in src
    assert "busy" in src and "innerHTML" not in src


def test_hidden_pages_are_not_reachable_by_odd_paths(site):
    h = signed_in(site)
    for path in ("//login.html", "/./login.html", "/runs.html/", "/login.html",
                 "/runs.html", "//runs.html", "/./runs.html"):
        for headers in ({}, h):
            status, _, body = req(site, "GET", path, headers=headers)
            assert status == 404 and body == b"not found", (path, status)


def test_the_net_catches_a_secret_in_its_json_escaped_form(site, monkeypatch):
    tricky = 'pa"ss\\wd\nwith-ünï-chars'
    monkeypatch.setenv("MY_SECRET_THING", tricky)
    monkeypatch.setitem(LOGS, 1, f"leaked: {tricky} end")
    h = signed_in(site)
    status, _, body = req(site, "GET", "/api/runs/1/log", headers=h)
    assert status == 500 and json.loads(body) == {"error": "response withheld"}


def test_runs_carry_a_server_computed_late_flag(site, monkeypatch):
    rows = [dict(ROWS[0], id=3, delay_minutes=10.0),             # exactly on the bar
            dict(ROWS[0], id=4, delay_minutes=10.1),
            dict(ROWS[0], id=5, delay_minutes=99.0, manual=True)]   # manual is never late
    monkeypatch.setattr(server, "_load_runs", lambda: list(rows))
    h = signed_in(site)
    got = json.loads(req(site, "GET", "/api/runs", headers=h)[2])["runs"]
    assert [r["late"] for r in got] == [False, True, False]
    assert "LATE_MINUTES" not in _static("runs.html") and "r.late" in _static("runs.html")


def test_login_405_allows_post_but_nothing_else_does(site):
    for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "BREW"):
        status, headers, _ = req(site, method, "/login")
        assert status == 405 and headers["Allow"] == "GET, HEAD, POST", method
        status, headers, _ = req(site, method, "/api/overview")
        assert status == 405 and headers["Allow"] == "GET, HEAD", method
    assert not hasattr(server, "_AUTH_PAGES")


def test_server_has_a_deep_backlog_and_the_handler_a_timeout(site):
    assert server.ThreadingHTTPServer.request_queue_size != 128
    assert type(site).request_queue_size == 128
    assert server.make_handler("a", True).timeout == 30
