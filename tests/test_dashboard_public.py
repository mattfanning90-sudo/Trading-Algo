"""The website is public on purpose: read-only, secret-free, and every visitor
shares one price download per region per 15 minutes (Task 13)."""
import http.client
import json
import threading
import time

import pandas as pd
import pytest

import trading_algo.paper_trade as pt
from trading_algo import data
from trading_algo.dashboard import api, overview, price_cache, server
from trading_algo.regions import get_region

REGION_US = get_region("US")
FAKE = (pd.DataFrame({"A": [1.0, 2.0]}), pd.Series([1.0, 2.0]))


@pytest.fixture(autouse=True)
def _fresh_cache():
    price_cache.clear()
    yield
    price_cache.clear()


def _start(account="pubacct", synthetic=True, **kw):
    httpd = server.create_server(account, synthetic=synthetic, port=0, **kw)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def request(httpd, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=30)
    try:
        conn.request(method, path)
        r = conn.getresponse()
        body = r.read()
        return r.status, dict(r.getheaders()), body
    finally:
        conn.close()


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "STATE_DIR", str(tmp_path))
    pt.init_account("pubacct", capital=300_000, synthetic=True)
    pt.run_daily("pubacct", synthetic=True)
    httpd = _start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_every_page_is_open(site):
    for path in ("/", "/index.html", "/api/overview", "/api/meta"):
        assert request(site, "GET", path)[0] == 200, path


def test_healthz_is_ok_without_db_or_data(site, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@127.0.0.1:1/none")  # pragma: allowlist secret
    def boom(*a, **k):
        raise RuntimeError("must not be touched")
    monkeypatch.setattr(pt, "latest_region_data", boom)
    monkeypatch.setattr(pt, "load_state", boom)
    monkeypatch.setattr(price_cache, "region_data", boom)
    status, _, body = request(site, "GET", "/healthz")
    assert status == 200 and body == b"ok"


def test_writes_are_not_allowed(site):
    for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "BREW"):
        status, headers, _ = request(site, method, "/api/overview")
        assert status == 405 and headers["Allow"] == "GET, HEAD"


def test_public_bind_needs_the_public_flag():
    with pytest.raises(SystemExit, match="--public"):
        server.serve(host="0.0.0.0", port=0)


def test_create_server_refuses_a_public_bind_too():
    with pytest.raises(SystemExit, match="--public"):
        server.create_server("x", synthetic=True, host="0.0.0.0", port=0)


def test_public_flag_reaches_serve(monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "serve", lambda *a, **k: seen.update(a=a, k=k))
    from trading_algo.dashboard import __main__ as cli
    cli.main(["--host", "0.0.0.0", "--public"])
    assert seen["k"]["public"] is True


def test_many_visitors_share_one_download():
    calls = []

    def loader(region, s):
        calls.append(region.key)
        return FAKE
    for _ in range(10):
        price_cache.region_data(REGION_US, False, loader=loader, clock=lambda: 100.0)
    assert calls == ["US"]
    price_cache.region_data(REGION_US, False, loader=loader, clock=lambda: 100.0 + 901)
    assert calls == ["US", "US"]


def test_synthetic_bypasses_the_cache():
    calls = []
    loader = lambda region, s: calls.append(1) or FAKE  # noqa: E731
    for _ in range(3):
        price_cache.region_data(REGION_US, True, loader=loader, clock=lambda: 1.0)
    assert len(calls) == 3


def test_simultaneous_first_visits_download_once():
    calls = []

    def slow(region, s):
        calls.append(1)
        time.sleep(0.3)
        return FAKE
    threads = [threading.Thread(target=price_cache.region_data,
                                args=(REGION_US, False),
                                kwargs={"loader": slow}) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1


def test_a_failed_download_is_not_cached():
    calls = []

    def flaky(region, s):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("yahoo said no")
        return FAKE
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    with pytest.raises(RuntimeError):
        price_cache.region_data(REGION_US, False, loader=flaky, clock=clock)
    now[0] = 61.0                       # the failure is remembered for 60 s only
    assert price_cache.region_data(REGION_US, False, loader=flaky, clock=clock) is FAKE
    assert len(calls) == 2


def test_classic_view_goes_through_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "STATE_DIR", str(tmp_path))
    pt.init_account("pubacct", capital=300_000, synthetic=True)
    pt.run_daily("pubacct", synthetic=True)
    calls, fx_calls = [], []

    def fake_region(region, synthetic):
        calls.append(region.key)
        return data.synthetic_region(region)
    real_fx = pt.fx_snapshot

    def fake_fx(synthetic, prev=None, regions=None):
        fx_calls.append(1)
        return real_fx(True, prev=prev, regions=regions)
    monkeypatch.setattr(pt, "latest_region_data", fake_region)

    def no_network(*a, **k):
        raise RuntimeError("no network in tests")
    monkeypatch.setattr(price_cache, "fx_table", no_network)   # benchmark line
    monkeypatch.setattr(pt, "fx_snapshot", fake_fx)
    httpd = _start(synthetic=False)
    try:
        for _ in range(10):
            assert request(httpd, "GET", "/api/account/PUBACCT")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert len(calls) == len(set(calls)) and calls       # once per region
    assert len(fx_calls) == 1


def test_no_secret_in_any_response(site, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "x" * 30)
    monkeypatch.setenv("DATABASE_URL_X_SECRET", "supersecretpw")
    monkeypatch.setenv("API_KEY_FOR_NEWS", "newskey-abcdef123")
    for path in ("/", "/api/overview", "/api/meta", "/api/account/FULL",
                 "/api/account/PUBACCT", "/api/state", "/healthz"):
        status, _, body = request(site, "GET", path)
        assert status != 500, path
        text = body.decode()
        assert "ghp_" not in text and "supersecretpw" not in text, path
        assert b"response withheld" not in body, path


def test_the_net_withholds_a_leaked_secret(site, monkeypatch, capsys):
    monkeypatch.setenv("MY_SECRET_THING", "hunter2hunter2")
    monkeypatch.setattr(overview, "build_overview",
                        lambda hints: {"oops": "hunter2hunter2"})
    status, _, body = request(site, "GET", "/api/overview")
    assert status == 500 and json.loads(body) == {"error": "response withheld"}
    err = capsys.readouterr().err
    assert "MY_SECRET_THING" in err and "hunter2" not in err


def test_short_values_do_not_trip_the_net(site, monkeypatch):
    monkeypatch.setenv("MY_SECRET_THING", "abc")       # < 8 chars
    assert request(site, "GET", "/api/meta")[0] == 200


def test_path_traversal_is_still_404(site):
    assert request(site, "GET", "/../server.py")[0] == 404
    assert request(site, "GET", "/%2e%2e/server.py")[0] == 404


# --- DB blips (Postgres mode) ------------------------------------------------
def test_shared_creates_one_connection_under_threads(monkeypatch):
    pytest.importorskip("psycopg")
    from trading_algo import pg_store
    pg_store.reset_shared()
    made = []

    class Conn:
        closed = False
        broken = False

    def slow_connect(url=None):
        time.sleep(0.2)
        made.append(1)
        return Conn()
    monkeypatch.setattr(pg_store, "connect", slow_connect)
    got = []
    ts = [threading.Thread(target=lambda: got.append(pg_store.shared()))
          for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    try:
        assert len(made) == 1 and len({id(c) for c in got}) == 1
    finally:
        pg_store._shared = None


def test_a_db_blip_is_retried_once(site, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@127.0.0.1:1/none")  # pragma: allowlist secret
    resets, calls = [], []
    monkeypatch.setattr(pg_store, "reset_shared", lambda *a: resets.append(1))

    def flaky(hints):
        calls.append(1)
        if len(calls) == 1:
            raise psycopg.OperationalError("server closed the connection")
        return {"ok": True}
    monkeypatch.setattr(overview, "build_overview", flaky)
    status, _, body = request(site, "GET", "/api/overview")
    assert status == 200 and json.loads(body) == {"ok": True}
    assert len(calls) == 2 and len(resets) == 1


def test_a_persistent_db_outage_is_a_clean_503(site, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@127.0.0.1:1/none")  # pragma: allowlist secret
    monkeypatch.setattr(pg_store, "reset_shared", lambda *a: None)

    def down(hints):
        raise psycopg.OperationalError("connection refused")
    monkeypatch.setattr(overview, "build_overview", down)
    status, _, body = request(site, "GET", "/api/overview")
    assert status == 503
    assert json.loads(body) == {
        "error": "the database is unavailable — try again shortly"}
    assert b"Traceback" not in body and b"refused" not in body


def test_api_module_has_no_direct_uncached_fetch():
    """build_snapshot's market data goes through price_cache, not paper_trade."""
    import inspect
    src = inspect.getsource(api)
    assert "paper_trade.latest_region_data" not in src
    assert "paper_trade.fx_snapshot" not in src


# --- fix round 1 --------------------------------------------------------------
def test_waiters_share_the_leaders_failure():
    calls = []

    def failing(region, s):
        calls.append(1)
        time.sleep(0.3)
        raise RuntimeError("yahoo down")
    errors = []

    def visit():
        try:
            price_cache.region_data(REGION_US, False, loader=failing)
        except (RuntimeError, price_cache.PriceUnavailable) as exc:
            errors.append(exc)
    ts = [threading.Thread(target=visit) for _ in range(5)]
    t0 = time.monotonic()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(calls) == 1 and len(errors) == 5
    assert time.monotonic() - t0 < 1.0


def test_no_new_download_for_60s_after_a_failure():
    calls = []
    now = [100.0]

    def failing(region, s):
        calls.append(1)
        raise RuntimeError("down")
    clock = lambda: now[0]  # noqa: E731
    for dt in (0, 5, 59):
        now[0] = 100.0 + dt
        with pytest.raises((RuntimeError, price_cache.PriceUnavailable)):
            price_cache.region_data(REGION_US, False, loader=failing, clock=clock)
    assert len(calls) == 1
    now[0] = 100.0 + 61
    with pytest.raises(RuntimeError):
        price_cache.region_data(REGION_US, False, loader=failing, clock=clock)
    assert len(calls) == 2


def test_failing_refresh_serves_the_last_good_value():
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    good = lambda r, s: FAKE  # noqa: E731

    def failing(r, s):
        raise RuntimeError("down")
    price_cache.region_data(REGION_US, False, loader=good, clock=clock)
    now[0] = 901
    assert price_cache.region_data(REGION_US, False, loader=failing, clock=clock) is FAKE
    now[0] = 901 + 100       # past the 60 s window: retries, fails, still stale-good
    assert price_cache.region_data(REGION_US, False, loader=failing, clock=clock) is FAKE


def test_too_stale_value_is_an_error():
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731

    def failing(r, s):
        raise RuntimeError("down")
    price_cache.region_data(REGION_US, False, loader=lambda r, s: FAKE, clock=clock)
    now[0] = 24 * 3600 + 1
    with pytest.raises(RuntimeError):
        price_cache.region_data(REGION_US, False, loader=failing, clock=clock)


def test_fx_table_follows_the_same_rules(monkeypatch):
    from trading_algo import fx
    calls = []

    def failing(*a, **k):
        calls.append(1)
        raise RuntimeError("down")
    monkeypatch.setattr(fx, "load_fx", failing)
    for _ in range(3):
        with pytest.raises((RuntimeError, price_cache.PriceUnavailable)):
            price_cache.fx_table(["USD", "GBP"], "AUD", "2012-01-01")
    assert len(calls) == 1


def test_fx_snapshot_is_shared_but_carry_forward_is_per_book(monkeypatch):
    calls = []

    def fake(synthetic, prev=None, regions=None):
        calls.append(prev)
        return {"AUD": 1.0}                    # USD failed: omitted
    monkeypatch.setattr(pt, "fx_snapshot", fake)
    a = price_cache.fx_snapshot(False, {"USD": 0.7}, ["ASX", "US"])
    b = price_cache.fx_snapshot(False, {"USD": 0.9}, ["US", "ASX"])
    assert len(calls) == 1 and calls[0] is None
    assert a["USD"] == 0.7 and b["USD"] == 0.9


def test_old_entries_are_evicted():
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    for k in ("A", "B"):
        price_cache._get((k,), lambda: 1, clock)
    now[0] = 25 * 3600
    price_cache._get(("C",), lambda: 1, clock)
    assert set(price_cache._entries) == {("C",)}


def test_a_secret_in_the_url_changes_nothing(site, monkeypatch):
    monkeypatch.setenv("SITE_PASSWORD", "letmein2026!!")
    right = request(site, "GET", "/api/account/letmein2026!!")
    wrong = request(site, "GET", "/api/account/zzzzzzzzzzzzz")
    assert right[0] == wrong[0] == 404 and right[2] == wrong[2]
    assert b"letmein" not in right[2]
    assert request(site, "GET", "/api/backtest/letmein2026!!")[2] == \
        request(site, "GET", "/api/backtest/zzzzzzzzzzzzz")[2]


def test_static_files_are_exempt_from_the_net(site, monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "<!doctype html")      # appears in index.html
    assert request(site, "GET", "/")[0] == 200


def test_reset_shared_only_resets_the_failed_connection(monkeypatch):
    pytest.importorskip("psycopg")
    from trading_algo import pg_store

    class Conn:
        closed = False
        broken = False

        def close(self):
            self.closed = True
    old, new = Conn(), Conn()
    pg_store._shared = new
    try:
        pg_store.reset_shared(old)          # someone already reconnected
        assert pg_store._shared is new and not new.closed
        pg_store.reset_shared(new)
        assert pg_store._shared is None and new.closed
    finally:
        pg_store._shared = None


def test_connect_has_a_timeout(monkeypatch):
    pytest.importorskip("psycopg")
    from trading_algo import pg_store
    seen = {}
    monkeypatch.setattr(pg_store.psycopg, "connect",
                        lambda url, **kw: seen.update(kw))
    pg_store.connect("postgresql://x")
    assert seen["connect_timeout"] == 10


# --- fix round 2 --------------------------------------------------------------
def _failing(r, s):
    raise RuntimeError("down")


def test_negative_cache_raises_a_fresh_exception_each_time():
    price_cache.region_data  # noqa: B018
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    with pytest.raises(RuntimeError):
        price_cache.region_data(REGION_US, False, loader=_failing, clock=clock)
    seen, lengths = [], []
    for i in range(1, 30):
        now[0] = float(i)
        with pytest.raises(price_cache.PriceUnavailable) as ei:
            price_cache.region_data(REGION_US, False, loader=_failing, clock=clock)
        seen.append(ei.value)
        tb, n = ei.value.__traceback__, 0
        while tb:
            n, tb = n + 1, tb.tb_next
        lengths.append(n)
    assert len({id(x) for x in seen}) == len(seen)
    assert len(set(lengths)) == 1


def test_concurrent_inserts_and_eviction_never_crash():
    import sys
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    errors = []
    now = [0.0]

    def clock():
        return now[0]

    def worker(n):
        try:
            for i in range(300):
                now[0] += 500.0          # keeps old entries aging out
                price_cache._get((n, i), lambda: 1, clock)
        except Exception as exc:         # noqa: BLE001
            errors.append(exc)
    try:
        ts = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=60)
    finally:
        sys.setswitchinterval(old)
    assert errors == []


def test_a_waiter_gives_up_and_gets_the_last_good_value(monkeypatch):
    monkeypatch.setattr(price_cache, "WAIT_SECONDS", 0.2)
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    price_cache.region_data(REGION_US, False, loader=lambda r, s: FAKE, clock=clock)
    now[0] = 901
    release = threading.Event()

    def slow(r, s):
        release.wait(5)
        return FAKE
    leader = threading.Thread(target=price_cache.region_data, args=(REGION_US, False),
                              kwargs={"loader": slow, "clock": clock})
    leader.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    assert price_cache.region_data(REGION_US, False, loader=slow, clock=clock) is FAKE
    assert time.monotonic() - t0 < 2
    release.set()
    leader.join()


def test_a_waiter_with_nothing_to_serve_gets_a_clean_error(monkeypatch):
    monkeypatch.setattr(price_cache, "WAIT_SECONDS", 0.2)
    release = threading.Event()
    leader = threading.Thread(target=price_cache.region_data, args=(REGION_US, False),
                              kwargs={"loader": lambda r, s: release.wait(5) or FAKE})
    leader.start()
    time.sleep(0.1)
    with pytest.raises(price_cache.PriceUnavailable, match="still loading"):
        price_cache.region_data(REGION_US, False, loader=lambda r, s: FAKE)
    release.set()
    leader.join()


def test_unavailable_prices_are_a_fixed_text_503(site, monkeypatch):
    def boom(hints):
        raise price_cache.PriceUnavailable("prices unavailable: RuntimeError('x')")
    monkeypatch.setattr(overview, "build_overview", boom)
    status, _, body = request(site, "GET", "/api/overview")
    assert status == 503 and b"RuntimeError" not in body


def test_a_malformed_request_line_is_not_echoed(site):
    import socket
    s = socket.create_connection(("127.0.0.1", site.server_address[1]), timeout=10)
    s.sendall(b"GET /x HTTP/letmein2026!!\r\n\r\n")
    raw = b""
    while chunk := s.recv(4096):
        raw += chunk
    s.close()
    assert raw and b"letmein" not in raw and b"/x" not in raw


def test_a_sibling_directory_of_static_is_not_served(site):
    import os
    sib = os.path.join(os.path.dirname(server.STATIC_DIR), "static_x")
    os.makedirs(sib, exist_ok=True)
    path = os.path.join(sib, "secret.txt")
    try:
        with open(path, "w") as f:
            f.write("sibling")
        assert request(site, "GET", "/../static_x/secret.txt")[0] == 404
    finally:
        os.remove(path)
        os.rmdir(sib)


def test_repeated_failures_do_not_extend_stale_service_past_24h():
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    price_cache.region_data(REGION_US, False, loader=lambda r, s: FAKE, clock=clock)
    t = 901.0
    while t < 24 * 3600:                 # failing every 2 h keeps the entry alive
        now[0] = t
        assert price_cache.region_data(REGION_US, False, loader=_failing,
                                       clock=clock) is FAKE
        t += 7200
    now[0] = 24 * 3600 + 100
    with pytest.raises(RuntimeError):
        price_cache.region_data(REGION_US, False, loader=_failing, clock=clock)


def test_the_stale_log_names_the_key(capsys):
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    price_cache.region_data(REGION_US, False, loader=lambda r, s: FAKE, clock=clock)
    now[0] = 901
    price_cache.region_data(REGION_US, False, loader=_failing, clock=clock)
    assert "'US'" in capsys.readouterr().err
