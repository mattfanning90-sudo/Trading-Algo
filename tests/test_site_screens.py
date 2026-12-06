"""The website's screens (Task 21): the Midnight home screen at /, the book
screens, the terminal at /classic. In Postgres mode every book, document and
job run is read from the database, never from a file; there is no GitHub sync
and nothing is remembered per visitor (design 5.4)."""
import http.client
import json
import os
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import trading_algo.paper_trade as pt
from book_fixtures import FIXTURE, NOW, no_network, use_snapshot
from trading_algo import storage, verify
from trading_algo.dashboard import book_inputs, book_summary, overview, registry, server
from trading_algo.dashboard.book_service import BookService
from trading_algo.forex import fx_book

UTC = timezone.utc
STATIC = Path(server.STATIC_DIR)
KEYS = ["FULL", "ULTRA", "EXPERIMENTAL", "SMALL", "MATT", "PARTNER", "MULTI", "DAY"]
DB_DOWN = {"error": "the database is unavailable — try again shortly"}


def _start():
    from trading_algo.dashboard import website
    httpd = server.create_server("full", False, "127.0.0.1", 0,
                                 **website.server_options(now=lambda: NOW))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _stop(httpd):
    httpd.shutdown()
    httpd.server_close()


def request(httpd, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=120)
    try:
        conn.request(method, path)
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def _empty_state_dirs(root: Path, monkeypatch) -> Path:
    """Point every book reader at an EMPTY folder, so a file read finds nothing."""
    empty = root / "empty"
    empty.mkdir()
    for mod in (pt, fx_book):
        monkeypatch.setattr(mod, "STATE_DIR", str(empty))
    monkeypatch.setenv("MOMENTUM_STATE_DIR", str(empty))
    monkeypatch.setenv("FX_STATE_DIR", str(empty))
    return empty


@pytest.fixture
def site(tmp_path, monkeypatch):
    """File mode (no DATABASE_URL): the frozen 13 Oct books on disk."""
    use_snapshot(tmp_path, monkeypatch)
    no_network(monkeypatch)
    httpd = _start()
    yield httpd
    _stop(httpd)


# --- pages --------------------------------------------------------------------
def test_site_landing_is_the_home_screen(site):
    status, body = request(site, "GET", "/")
    assert status == 200 and body == (STATIC / "home.html").read_bytes()


def test_classic_view_is_reachable(site):
    status, body = request(site, "GET", "/classic")
    assert status == 200 and body == (STATIC / "index.html").read_bytes()


def test_without_site_the_terminal_stays_at_root():
    httpd = server.create_server("full", False, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert request(httpd, "GET", "/")[1] == (STATIC / "index.html").read_bytes()
        assert request(httpd, "GET", "/classic")[0] == 404
    finally:
        _stop(httpd)


def test_writes_are_refused_on_every_site_route(site):
    assert request(site, "HEAD", "/")[0] == 200
    for path in ("/", "/classic", "/api/home", "/api/summary/FULL"):
        for method in ("POST", "PUT", "DELETE"):
            assert request(site, method, path)[0] == 405, (method, path)


def test_the_site_flag_wires_the_home_screen_and_the_book_screens(monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "serve", lambda *a, **k: seen.update(a=a, k=k))
    from trading_algo.dashboard import __main__ as cli
    cli.main(["--site", "--host", "0.0.0.0", "--public"])
    k = seen["k"]
    assert k["site"] is True and k["public"] is True and callable(k["home"])
    assert isinstance(k["books"], BookService)
    assert k["books"]._marks._online() is True            # live prices on the site


# --- the home screen's answer --------------------------------------------------
def test_site_without_a_database_shows_the_books_and_no_jobs(site):
    status, body = request(site, "GET", "/api/home")
    data = json.loads(body)
    assert status == 200 and data["jobs"] == []
    assert {b["key"] for b in data["books"]} == set(KEYS)
    assert data["snapshot"] == {"source": "site", "sha": None, "committed_at": None,
                                "changed": False, "offline": False, "error": None}


def test_sync_query_is_ignored_on_the_site(site, monkeypatch):
    from trading_algo.home import jobs, sync

    def github(*a, **k):
        raise AssertionError("the site contacted GitHub")
    monkeypatch.setattr(sync, "sync", github)
    monkeypatch.setattr(jobs, "check", github)
    monkeypatch.setattr(jobs, "fetch_runs", github)
    status, body = request(site, "GET", "/api/home?sync=1")
    assert status == 200 and json.loads(body)["snapshot"]["source"] == "site"


def _run(conn, job, slot, status="ok"):
    conn.execute("INSERT INTO job_runs (job, slot, started_at, finished_at, status) "
                 "VALUES (%s, %s, %s, %s, %s)",
                 (job, slot, slot + timedelta(minutes=1), slot + timedelta(minutes=2), status))


def test_home_reads_job_health_from_job_runs(pg_backend, monkeypatch):
    from trading_algo import pg_store
    _empty_state_dirs(pg_backend, monkeypatch)
    conn = pg_store.shared()
    _run(conn, "daytrader", datetime(2026, 10, 12, 20, 7, tzinfo=UTC))   # history begins Mon
    _run(conn, "fx", datetime(2026, 10, 12, 23, 0, tzinfo=UTC))
    _run(conn, "daytrader", datetime(2026, 10, 13, 11, 7, tzinfo=UTC))
    # No equity row for Mon 21:30: at Tue 12:00 that slot is 14.5 hours old.
    httpd = _start()
    try:
        status, body = request(httpd, "GET", "/api/home")
    finally:
        _stop(httpd)
    data = json.loads(body)
    assert status == 200
    assert [j["name"] for j in data["jobs"]] == ["equity", "fx", "daytrader"]
    jobs = {j["name"]: j for j in data["jobs"]}
    assert jobs["equity"] == {"name": "equity", "label": "Shares (daily)", "state": "missed",
                              "summary": "Shares (daily) didn't run for its Mon 21:30 UTC slot",
                              "last_run_at": None, "url": None}
    assert jobs["fx"]["state"] == "ok" and jobs["fx"]["summary"] == "Currencies (daily) ran Mon 23:01 UTC"
    assert jobs["daytrader"]["state"] == "ok"
    assert data["verdict"] == "act"
    assert {"level": "act", "book": None, "url": None,
            "text": "Shares (daily) didn't run for its Mon 21:30 UTC slot"} in data["attention"]


SLOT = datetime(2026, 10, 12, 21, 30, tzinfo=UTC)
RAN = datetime(2026, 10, 13, 8, 31, tzinfo=ZoneInfo("Australia/Sydney"))   # = Mon 21:31 UTC


@pytest.mark.parametrize("health, state, summary, last_run_at", [
    ({"state": "ok", "last_status": "running", "last_started_at": RAN},
     "running", "Shares (daily) is running now", "2026-10-12T21:31:00+00:00"),
    ({"state": "ok", "last_status": "ok", "last_started_at": RAN},
     "ok", "Shares (daily) ran Mon 21:31 UTC", "2026-10-12T21:31:00+00:00"),
    ({"state": "failed", "last_status": "failed", "last_started_at": RAN},
     "failed", "Shares (daily) failed at Mon 21:31 UTC", "2026-10-12T21:31:00+00:00"),
    ({"state": "failed", "last_status": "abandoned", "last_started_at": RAN},
     "failed", "Shares (daily) failed at Mon 21:31 UTC", "2026-10-12T21:31:00+00:00"),
    ({"state": "missed", "last_status": None, "last_started_at": None},
     "missed", "Shares (daily) didn't run for its Mon 21:30 UTC slot", None),
    ({"state": "late", "last_status": None, "last_started_at": None},
     "late", "Shares (daily) is late for its Mon 21:30 UTC slot", None),
    ({"state": "ok", "last_status": None, "last_started_at": None},
     "ok", "Shares (daily) is due for its Mon 21:30 UTC slot", None),
    ({"state": "ok", "last_status": None, "last_started_at": None, "last_slot": None},
     "ok", "Shares (daily): no run recorded yet", None),
])
def test_job_status_in_plain_english(health, state, summary, last_run_at):
    from trading_algo.dashboard import website
    got = website.job_status({"job": "equity", "last_slot": SLOT, **health})
    assert got == {"name": "equity", "label": "Shares (daily)", "state": state,
                   "summary": summary, "last_run_at": last_run_at, "url": None}


def test_only_the_three_trading_jobs_are_on_the_home_screen():
    from trading_algo.dashboard import website
    assert website.JOBS == {"equity": "Shares (daily)", "fx": "Currencies (daily)",
                            "daytrader": "DAYTRADER (hourly)"}


# --- Postgres: nothing read from files ---------------------------------------------
@pytest.fixture
def pg_site(pg_backend, monkeypatch):
    """Postgres mode: the frozen books and documents imported, every state folder
    empty, the Mac app's folder pointed at a temp path."""
    from trading_algo import state_io
    empty = _empty_state_dirs(pg_backend, monkeypatch)
    monkeypatch.setenv("MOMENTUM_HOME_DIR", str(pg_backend / "app"))
    state_io.import_dir(str(FIXTURE))
    no_network(monkeypatch)
    httpd = _start()
    yield httpd, empty
    _stop(httpd)


def test_site_writes_no_seen_file(pg_site, pg_backend, monkeypatch):
    from trading_algo.home import seen
    httpd, empty = pg_site

    def no_write(*a, **k):
        raise AssertionError("the site wrote a seen file")
    monkeypatch.setattr(seen, "_save", no_write)
    assert request(httpd, "GET", "/api/home")[0] == 200          # a first visit
    real = verify.verify_all

    def with_a_new_warning(**kw):                              # appears after that visit
        out = real(**kw)
        out["equity:full"] = [*out.get("equity:full", []),
                              verify.Finding(verify.WARN, "full", "test-new", "A brand-new warning")]
        return out
    monkeypatch.setattr(verify, "verify_all", with_a_new_warning)
    status, body = request(httpd, "GET", "/api/home")
    data = json.loads(body)
    assert status == 200
    assert "A brand-new warning" in [k["text"] for k in data["known"]]
    assert "A brand-new warning" not in [a["text"] for a in data["attention"]]
    assert list(empty.iterdir()) == [] and not (pg_backend / "app").exists()


def test_book_inputs_reads_champions_from_postgres(pg_backend, monkeypatch):
    state = pg_backend / "state"
    state.mkdir()
    for mod in (pt, fx_book):
        monkeypatch.setattr(mod, "STATE_DIR", str(state))
    storage.db_save(fx_book._db_path(), "matt",
                    json.loads((FIXTURE / "fx_state_matt.json").read_text()))
    storage.write_doc(str(state / "champions_matt.json"),
                      {"roster": [{"gid": "a"}, {"gid": "b"}], "meta": {}})
    # A stale file on disk must be ignored once DATABASE_URL is set.
    (state / "champions_matt.json").write_text(json.dumps({"roster": [{}] * 5}))
    inp = book_inputs.load_inputs(registry.resolve("MATT"), NOW)
    assert inp.roster == 2


def test_postgres_site_reads_every_book_and_document_from_postgres(tmp_path, monkeypatch,
                                                                   pg_backend):
    """The same frozen books, once from files and once from Postgres with every
    state folder EMPTY, give the same answers: nothing reached a file."""
    from trading_algo import state_io
    paths = ["/api/home"] + [f"/api/summary/{k}" for k in KEYS] + ["/api/positions/FULL",
                                                                   "/api/positions/MATT"]
    url = os.environ["DATABASE_URL"]
    monkeypatch.delenv("DATABASE_URL")                       # 1. files
    use_snapshot(tmp_path, monkeypatch)
    no_network(monkeypatch)
    httpd = _start()
    try:
        want = {p: request(httpd, "GET", p) for p in paths}
        monkeypatch.setenv("DATABASE_URL", url)              # 2. Postgres, empty folders
        state_io.import_dir(str(tmp_path / "state"))
        empty = _empty_state_dirs(tmp_path, monkeypatch)
        got = {p: request(httpd, "GET", p) for p in paths}
    finally:
        _stop(httpd)
    for p in paths:
        assert want[p][0] == got[p][0] == 200, p
        w, g = json.loads(want[p][1]), json.loads(got[p][1])
        if p == "/api/home":
            assert w.pop("jobs") == [] and [j["name"] for j in g.pop("jobs")] == [
                "equity", "fx", "daytrader"]
            assert {b["key"] for b in g["books"]} == set(KEYS)
        assert g == w, p
    assert list(empty.iterdir()) == []


@pytest.fixture
def web_ro(pg_backend, pg_url, monkeypatch):
    """The website's read-only login, made by migrate as in production (see the
    ``role`` fixture in test_pg_web_role, whose module skips at import without
    psycopg, so it is mirrored here rather than imported); dropped afterwards."""
    import uuid

    import psycopg
    from test_pg_web_role import url_with_user

    from trading_algo import pg_store
    name = f"web_{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("WEB_DB_ROLE", name)
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    pg_store.migrate(pg_store.shared())
    try:
        yield name, url_with_user(pg_url, name, "pw")
    finally:
        pg_store.reset_shared()
        with psycopg.connect(pg_url.split("?")[0], autocommit=True) as admin:
            admin.execute(f'DROP OWNED BY "{name}"')
            admin.execute(f'DROP ROLE "{name}"')


def test_the_site_runs_on_the_read_only_web_login(web_ro, pg_backend, monkeypatch):
    """Seeded as the worker, then served with DATABASE_URL = the web_ro login, which
    can read and write nothing: every site route answers with the seeded books."""
    from trading_algo import pg_store, state_io
    role, url = web_ro
    state_io.import_dir(str(FIXTURE))
    _run(pg_store.shared(), "fx", datetime(2026, 10, 12, 23, 0, tzinfo=UTC))
    empty = _empty_state_dirs(pg_backend, monkeypatch)
    monkeypatch.setenv("MOMENTUM_HOME_DIR", str(pg_backend / "app"))
    monkeypatch.setenv("DATABASE_URL", url)
    pg_store.reset_shared()
    no_network(monkeypatch)
    httpd = _start()
    try:
        got = {p: request(httpd, "GET", p) for p in
               ["/", "/api/home"] + [f"/api/{v}/{k}" for v in ("summary", "positions") for k in KEYS]}
        assert pg_store.shared().execute("SELECT current_user").fetchone()[0] == role
    finally:
        _stop(httpd)
    assert {p: s for p, (s, _) in got.items() if s != 200} == {}
    assert got["/"][1] == (STATIC / "home.html").read_bytes()
    home = json.loads(got["/api/home"][1])
    assert {b["key"] for b in home["books"]} == set(KEYS)
    assert {j["name"]: j["summary"] for j in home["jobs"]}["fx"] == "Currencies (daily) ran Mon 23:01 UTC"
    for k in KEYS:
        assert json.loads(got[f"/api/summary/{k}"][1])["key"] == k
    assert list(empty.iterdir()) == [] and not (pg_backend / "app").exists()


# --- errors -------------------------------------------------------------------
def test_an_unreachable_database_is_a_clean_503_on_the_site_routes(site, monkeypatch):
    pytest.importorskip("psycopg")
    from trading_algo import pg_store
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@127.0.0.1:1/none")  # pragma: allowlist secret
    resets = []
    monkeypatch.setattr(pg_store, "reset_shared", lambda *a: resets.append(1))
    paths = ("/api/home", "/api/summary/FULL", "/api/positions/FULL", "/api/marks/FULL")
    for path in paths:
        status, body = request(site, "GET", path)
        assert status == 503 and json.loads(body) == DB_DOWN, path
    assert len(resets) == len(paths)                         # each retried once


def test_unavailable_prices_are_a_fixed_text_503_on_the_book_routes(site, monkeypatch):
    from trading_algo.dashboard import price_cache

    def no_prices(inp):
        raise price_cache.PriceUnavailable("prices unavailable: RuntimeError('x')")
    monkeypatch.setattr(book_summary, "summarise", no_prices)
    status, body = request(site, "GET", "/api/summary/FULL")
    assert status == 503 and b"RuntimeError" not in body


def test_any_other_error_is_a_fixed_text_500(site, monkeypatch):
    monkeypatch.setattr(overview, "build_overview", lambda *a: 1 / 0)
    status, body = request(site, "GET", "/api/home")
    assert status == 500 and json.loads(body) == {"error": "internal server error"}


def test_the_secret_net_covers_the_home_answer(site, monkeypatch):
    monkeypatch.setenv("MY_SECRET_THING", "hunter2hunter2")
    monkeypatch.setattr(overview, "build_overview", lambda *a: {
        "accounts": [], "groups": [{"name": "hunter2hunter2", "aum": 0.0, "initial": 0.0}]})
    status, body = request(site, "GET", "/api/home")
    assert status == 500 and json.loads(body) == {"error": "response withheld"}


# --- the page's wording ---------------------------------------------------------
_RENDER = r"""
const fs = require("fs"), vm = require("vm");
const [dir, then] = process.argv.slice(1);
const data = JSON.parse(fs.readFileSync(0, "utf8"));    // null: /api/home fails
const el = () => ({innerHTML: "", querySelectorAll: () => []});
const els = {sidebar: el(), main: el()};
const onKey = [], fetched = [], presses = [];
const answer = (url) => (url.startsWith("/api/home") && data !== null
  ? {ok: true, json: async () => data} : {ok: false, status: url.startsWith("/api/home") ? 503 : 500});
const ctx = {console, setTimeout, clearTimeout, setInterval: () => 0, CSS: {escape: String},
  document: {getElementById: (id) => els[id], activeElement: null,
             addEventListener: (type, fn) => { if (type === "keydown") onKey.push(fn); },
             querySelector: () => null, querySelectorAll: () => []},
  fetch: async (url) => { fetched.push(url); return answer(url); }};
ctx.window = ctx;
vm.createContext(ctx);
for (const f of ["blocks.js", "screens/book_overview.js", "screens/book_positions.js", "home.js"]) {
  vm.runInContext(fs.readFileSync(`${dir}/${f}`, "utf8"), ctx, {filename: f});
}
// "book": then open the first book, whose screens fail to load
if (then === "book") setTimeout(() => vm.runInContext("select(bookKeys()[0])", ctx), 200);
// "keys": press Cmd-R, Ctrl-Shift-R, Cmd-1, Ctrl-0; note which the page took from the browser
if (then === "keys") setTimeout(() => {
  for (const [key, mods] of [["r", {metaKey: true}], ["R", {ctrlKey: true, shiftKey: true}],
                             ["1", {metaKey: true}], ["0", {ctrlKey: true}]]) {
    const e = {key, metaKey: false, ctrlKey: false, shiftKey: false, ...mods, taken: false};
    e.preventDefault = () => { e.taken = true; };
    onKey.forEach((fn) => fn(e));
    presses.push({key, taken: e.taken, selected: vm.runInContext("selected", ctx)});
  }
}, 200);
setTimeout(() => process.stdout.write(then === "keys"
  ? JSON.stringify({presses, fetched}) : els.main.innerHTML), 400);
"""


def _render(payload: dict | None, then: str = "") -> str:
    done = subprocess.run(["node", "-e", _RENDER, str(STATIC), then], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


MAC_SNAPSHOT = {"sha": "abc", "committed_at": "2026-10-13T06:45:11Z", "changed": True,
                "offline": False, "error": None}                      # the Mac app: no source


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_page_drops_github_wording_on_the_site_only(site):
    data = json.loads(request(site, "GET", "/api/home")[1])
    data["jobs_unknown"] = True
    on_site = _render(data)
    assert "Books saved on GitHub" not in on_site and "⌘R" not in on_site
    assert "GitHub status unknown" not in on_site and " · job status unknown</span>" in on_site
    assert '<p class="foot">Oldest core book updated ' in on_site
    data["snapshot"] = MAC_SNAPSHOT
    on_mac = _render(data)
    assert '<p class="foot">Books saved on GitHub ' in on_mac
    assert " · oldest core book updated " in on_mac and " · ⌘R to refresh</p>" in on_mac
    assert " · GitHub status unknown</span>" in on_mac


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_site_footer_has_a_sign_in_link_and_the_mac_footer_does_not(site):
    data = json.loads(request(site, "GET", "/api/home")[1])
    on_site = _render(data)
    foot = on_site[on_site.index('<p class="foot">'):]
    assert foot.endswith(' · <a href="login">Sign in</a></p>'), foot   # /login from /
    data["books"] = []                                       # no core book: the link stays
    assert '<p class="foot"><a href="login">Sign in</a></p>' in _render(data)
    data["snapshot"] = MAC_SNAPSHOT
    assert "Sign in" not in _render(data)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_load_failures_say_refresh_the_page_and_the_site_never_says_cmd_r(site):
    assert ("The home screen couldn't load its data (HTTP 503). Refresh the page to try again."
            in _render(None))                               # before any payload: both apps
    data = json.loads(request(site, "GET", "/api/home")[1])
    on_site = _render(data, "book")
    assert "Couldn't load this book (HTTP 500). Refresh the page to try again." in on_site
    assert "⌘R" not in on_site
    data["snapshot"] = MAC_SNAPSHOT
    assert "Couldn't load this book (HTTP 500). ⌘R to retry." in _render(data, "book")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_site_leaves_reload_tabs_and_zoom_to_the_browser(site):
    """Cmd/Ctrl-R (with or without Shift) and Cmd/Ctrl-0..9 stay the browser's on the
    site, and in either app before its first answer; the Mac app keeps them once loaded."""
    data = json.loads(request(site, "GET", "/api/home")[1])
    for payload in (data, None):                          # the site; no answer yet
        got = json.loads(_render(payload, "keys"))
        assert [p["taken"] for p in got["presses"]] == [False] * 4, payload is None
        assert [p["selected"] for p in got["presses"]] == [None] * 4
        assert not [u for u in got["fetched"] if "sync=1" in u]
    data["snapshot"] = MAC_SNAPSHOT
    got = json.loads(_render(data, "keys"))
    assert [p["taken"] for p in got["presses"]] == [True] * 4
    assert [p["selected"] for p in got["presses"]] == [None, None, data["books"][0]["key"], None]
    assert got["fetched"].count("/api/home?sync=1") == 2


def test_no_books_on_the_site_says_so_plainly(tmp_path, monkeypatch):
    from trading_algo.dashboard import home
    _empty_state_dirs(tmp_path, monkeypatch)
    httpd = _start()
    try:
        data = json.loads(request(httpd, "GET", "/api/home")[1])
    finally:
        _stop(httpd)
    assert data["verdict"] == "nodata"
    assert data["attention"] == [{"level": "look", "book": None, "url": None,
                                  "text": "No book data yet."}]
    assert home.attention([], [], [])["items"][0]["text"] == (      # the Mac app: unchanged
        "No book data yet — connect to the internet and refresh (⌘R)")
