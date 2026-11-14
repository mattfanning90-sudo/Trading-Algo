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
    def boom(*a, **k):
        raise RuntimeError("must not be touched")
    monkeypatch.setattr(pt, "latest_region_data", boom)
    monkeypatch.setattr(pt, "load_state", boom)
    monkeypatch.setattr(price_cache, "region_data", boom)
    status, _, body = request(site, "GET", "/healthz")
    assert status == 200 and body == b"ok"


def test_writes_are_not_allowed(site):
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        status, headers, _ = request(site, method, "/api/overview")
        assert status == 405 and headers["Allow"] == "GET, HEAD"


def test_public_bind_needs_the_public_flag():
    with pytest.raises(SystemExit, match="--public"):
        server.serve(host="0.0.0.0", port=0)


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
    with pytest.raises(RuntimeError):
        price_cache.region_data(REGION_US, False, loader=flaky)
    assert price_cache.region_data(REGION_US, False, loader=flaky) is FAKE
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
        assert status != 500 or path == "/api/account/FULL", path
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
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@127.0.0.1:1/none")
    resets, calls = [], []
    monkeypatch.setattr(pg_store, "reset_shared", lambda: resets.append(1))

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
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@127.0.0.1:1/none")
    monkeypatch.setattr(pg_store, "reset_shared", lambda: None)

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
