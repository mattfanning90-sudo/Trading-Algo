"""The public site says how old its data is; the publish workflow runs daily."""
import json
import os

import pytest
import yaml

from trading_algo import paper_trade
from trading_algo.dashboard import export
from trading_algo.forex import fx_book

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "publish-site.yml")


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(fx_book, "STATE_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LIVE_SITE_URL", raising=False)
    return tmp_path


def _book(d, prefix, name, history):
    (d / f"{prefix}{name}.json").write_text(json.dumps({"equity_history": history}))


def _site(tmp_path):
    out = tmp_path / "index.html"
    export.main(["--site", "--synthetic", "-o", str(out)])
    return out.read_text(encoding="utf-8")


def test_landing_page_says_how_old_the_data_is(state_dir, tmp_path):
    _book(state_dir, "paper_state_", "full", [["2026-11-12", 100.0], ["2026-11-13", 101.0]])
    assert "Data as of 2026-11-13 (UTC). Updated once a day." in _site(tmp_path)


def test_data_as_of_newest_across_equity_and_fx_shapes(state_dir):
    _book(state_dir, "paper_state_", "full", [["2026-11-10", 1.0]])
    _book(state_dir, "fx_state_matt", "", [["2026-11-12", 1.0], ["2026-11-14 05:00", 2.0]])
    _book(state_dir, "fx_state_partner", "", [])          # no history
    (state_dir / "paper_state_bad.json").write_text(json.dumps({}))   # no key
    assert export.data_as_of() == "2026-11-14"


def test_data_as_of_tolerates_unvaluable_rows(state_dir):
    _book(state_dir, "paper_state_", "full",
          [["2026-11-12", 1.0], [None, None], ["junk"], "x", ["2026-11-13", float("nan")]])
    assert export.data_as_of() == "2026-11-13"


def test_no_books_says_no_data_yet(state_dir, tmp_path):
    assert export.data_as_of() is None
    assert "No data yet." in _site(tmp_path)


def test_live_url_is_escaped_and_https_only(state_dir, tmp_path, monkeypatch):
    _book(state_dir, "paper_state_", "full", [["2026-11-13", 1.0]])
    monkeypatch.setenv("LIVE_SITE_URL", "https://x.example/a")
    html = _site(tmp_path)
    assert 'Live version: <a href="https://x.example/a">https://x.example/a</a>' in html
    evil = 'https://x.example/"><script>alert(1)</script>'
    monkeypatch.setenv("LIVE_SITE_URL", evil)
    html = _site(tmp_path)
    assert evil not in html and "&quot;&gt;&lt;script&gt;" in html
    monkeypatch.setenv("LIVE_SITE_URL", "javascript:alert(1)")
    assert "Live version" not in _site(tmp_path)


def test_publish_site_workflow_rebuilds_daily_and_links_the_live_site():
    with open(WORKFLOW) as f:
        wf = yaml.safe_load(f)
    on = wf.get("on", wf.get(True))        # PyYAML reads the key `on` as True
    assert set(on) == {"workflow_dispatch", "schedule"}
    assert on["schedule"] == [{"cron": "30 1 * * *"}]    # after the 23:45 UTC nightly export
    text = open(WORKFLOW).read()
    assert "deploy-pages@v5" in text
    assert "LIVE_SITE_URL: https://" in text
    assert "upload-pages-artifact@v5" in text and "git commit" not in text
    assert wf["permissions"] == {"pages": "write", "id-token": "write"} or all(
        j.get("permissions", wf["permissions"]).get("pages") == "write"
        for j in wf["jobs"].values())
