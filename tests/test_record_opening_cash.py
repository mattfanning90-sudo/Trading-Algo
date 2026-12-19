"""The one-off that records the live books' opening cash: adds one number, refuses
when the number does not explain the book, and can be taken out again."""
from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

import pytest

from trading_algo import paper_trade as pt
from trading_algo import verify

_SPEC = importlib.util.spec_from_file_location(
    "record_opening_cash",
    Path(__file__).resolve().parent.parent / "scripts" / "record_opening_cash.py")
roc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(roc)


@pytest.fixture
def books(tmp_path, monkeypatch):
    """The four books as they stood: opened on the recorded date, one buy made,
    no `opening_cash`, and the dollar since moved to 1.60."""
    monkeypatch.setattr(pt, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(pt, "fx_snapshot", lambda *a, **kw: dict(roc.OPENING_RATES))
    for account in roc.ACCOUNTS:
        pt.init_account(account, capital=10_000, synthetic=True, allocations={"US": 1.0})
        s = pt.load_state(account)
        us = s["sleeves"]["US"]
        del us["opening_cash"]
        us["cash"] -= 1001.0
        us["positions"] = {"AAPL": 10.0}
        s["trades"] = [{"date": "2026-11-16", "region": "US", "ticker": "AAPL",
                        "side": "BUY", "shares": 10, "fill": 100.0, "commission": 1.0,
                        "stamp_duty": 0.0, "currency": "USD"}]
        s["equity_history"] = [[roc.OPENED_ON, 10_000.0]]
        s["fx_snapshot"] = {"USD": 1.60}
        pt.save_state(account, s)
    return {a: pt.load_state(a) for a in roc.ACCOUNTS}


def test_apply_ends_the_false_warning_and_undo_restores_the_book_exactly(books):
    assert {f.code for f in verify.reconcile_equity("full", books["full"])} == {"cash-drift"}
    roc.main(["--apply"])
    for account, before in books.items():
        after = pt.load_state(account)
        assert verify.reconcile_equity(account, after) == []
        added = after["sleeves"]["US"].pop("opening_cash")
        assert added == pytest.approx(10_000 / 1.4709001017702126)
        assert after == before                      # nothing else was touched
    roc.main(["--undo"])
    assert {a: pt.load_state(a) for a in roc.ACCOUNTS} == books


def test_checking_writes_nothing(books):
    roc.main([])
    assert {a: pt.load_state(a) for a in roc.ACCOUNTS} == books


def test_a_book_that_really_is_missing_cash_is_refused(books):
    s = copy.deepcopy(books["full"])
    s["sleeves"]["US"]["cash"] -= 50.0
    pt.save_state("full", s)
    with pytest.raises(SystemExit, match="refused"):
        roc.main(["--apply"])
    assert pt.load_state("full") == s


def test_a_book_opened_on_another_day_is_refused(books):
    s = copy.deepcopy(books["full"])
    s["equity_history"] = [["2027-02-01", 10_000.0]]
    pt.save_state("full", s)
    with pytest.raises(SystemExit, match="not 2026-11-13"):
        roc.main(["--apply"])
