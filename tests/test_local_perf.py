"""Local-currency judgment: split a sleeve's AUD return into strategy vs FX."""
import importlib.util
import json
import os

import pytest

from trading_algo import local_perf as lp
from trading_algo import paper_trade as pt


def _row(date, values, fx, flows=None):
    r = {"date": date, "values": values, "fx": fx}
    if flows:
        r["flows"] = flows
    return r


def test_pure_fx_move_is_not_strategy_return():
    # Sleeve flat in USD; AUD weakens 10% => +10% in AUD, all of it FX.
    rows = [_row("d1", {"US": 1000.0}, {"US": 1.50}),
            _row("d2", {"US": 1000.0}, {"US": 1.65})]
    s = lp.sleeve_split(rows, "US")
    assert s["local_return"] == pytest.approx(0.0)
    assert s["aud_return"] == pytest.approx(0.10)
    assert s["fx_effect"] == pytest.approx(0.10)


def test_strategy_loss_masked_by_fx_gain():
    # The live `full` US case in miniature: -1% in USD, AUD line still positive.
    rows = [_row("d1", {"US": 1000.0}, {"US": 1.50}),
            _row("d2", {"US": 990.0}, {"US": 1.55})]
    s = lp.sleeve_split(rows, "US")
    assert s["local_return"] == pytest.approx(-0.01)
    assert s["aud_return"] > 0
    assert (1 + s["local_return"]) * (1 + s["fx_effect"]) == pytest.approx(1 + s["aud_return"])


def test_transfer_is_not_counted_as_return():
    # 500 USD deposited AFTER the d1 mark; nothing else changes.
    rows = [_row("d1", {"US": 1000.0}, {"US": 1.5}, flows={"US": 500.0}),
            _row("d2", {"US": 1500.0}, {"US": 1.5})]
    assert lp.sleeve_split(rows, "US")["local_return"] == pytest.approx(0.0)


def test_missing_mark_reanchors_instead_of_spanning_gap():
    rows = [_row("d1", {"US": 1000.0}, {"US": 1.5}),
            _row("d2", {}, {}),
            _row("d3", {"US": 2000.0}, {"US": 1.5}),     # unknown flow in the gap
            _row("d4", {"US": 2020.0}, {"US": 1.5})]
    s = lp.sleeve_split(rows, "US")
    assert s["local_return"] == pytest.approx(0.01)
    assert s["periods"] == 1


def test_book_constant_currency_weights_by_start_of_period_aud_share():
    # ASX (AUD) +2%, US flat in USD with AUD-weak FX +10%; equal AUD weights.
    rows = [_row("d1", {"ASX": 1500.0, "US": 1000.0}, {"ASX": 1.0, "US": 1.5}),
            _row("d2", {"ASX": 1530.0, "US": 1000.0}, {"ASX": 1.0, "US": 1.65})]
    b = lp.book_split(rows)
    assert b["constant_ccy_return"] == pytest.approx(0.5 * 0.02 + 0.5 * 0.0)
    assert b["aud_return"] == pytest.approx((1530 + 1650) / 3000 - 1)
    assert b["fx_effect"] > 0


def test_make_row_drops_zero_flows():
    r = lp.make_row("d", {"US": (1000.0, "USD", 1500.0)}, {"US": 1.5},
                    {"US": 0.0})
    assert r == {"date": "d", "values": {"US": 1000.0}, "fx": {"US": 1.5}}


def test_live_rows_win_over_backfill(tmp_path):
    (tmp_path / "local_history_acct.json").write_text(json.dumps({"rows": [
        _row("d1", {"US": 1.0}, {"US": 1.0}), _row("d2", {"US": 2.0}, {"US": 1.0})]}))
    state = {"account": "acct",
             lp.KEY: [_row("d2", {"US": 3.0}, {"US": 1.0}),
                      _row("d3", {"US": 4.0}, {"US": 1.0})]}
    rows = lp.local_rows(state, directory=str(tmp_path))
    assert [r["date"] for r in rows] == ["d1", "d2", "d3"]
    assert rows[1]["values"]["US"] == 3.0


def test_paper_run_records_local_history(tmp_path, monkeypatch, paper_cycle):
    monkeypatch.setattr(pt, "STATE_DIR", str(tmp_path))
    pt.init_account("loc", capital=300_000, synthetic=True)
    state = paper_cycle("loc", sessions=3)
    rows = state[lp.KEY]
    assert rows and len(rows) == len(state["sleeve_history"])
    for lrow, arow in zip(rows, state["sleeve_history"]):
        assert lrow["date"] == arow["date"]
        for k, v in lrow["values"].items():
            # local x rate reproduces the AUD mark the book already records
            assert v * lrow["fx"][k] == pytest.approx(arow[k], abs=0.02)
    rep = lp.report(state, "loc")
    assert set(rep["sleeves"]) == set(state["sleeves"])
    assert rep["book"]["periods"] == len(rows) - 1


# --- the git backfill ------------------------------------------------------

def _load_backfill():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts",
                        "backfill_local_history.py")
    spec = importlib.util.spec_from_file_location("backfill_local_history", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _version(hist, usd):
    return {"sleeves": {"US": {"currency": "USD"}}, "base_currency": "AUD",
            "sleeve_history": hist, "fx_snapshot": {"USD": usd}}


def test_backfill_uses_rate_from_commit_where_row_first_appears():
    bf = _load_backfill()
    h1 = [{"date": "d1", "US": 1500.0}]
    h2 = h1 + [{"date": "d2", "US": 1600.0}]
    versions = [_version(h1, 1.5),
                _version(h1, 1.6),          # later same-day run moved the rate
                _version(h2, 1.6)]
    rows, skipped = bf.reconstruct(versions, _version(h2, 1.7))
    assert [r["values"]["US"] for r in rows] == [1000.0, 1000.0]   # 1500/1.5, 1600/1.6
    assert skipped == []


def test_backfill_skips_batched_rows_and_other_incarnations():
    bf = _load_backfill()
    old_book = _version([{"date": "d0", "US": 999.0}], 1.5)
    batched = _version([{"date": "d1", "US": 1500.0}, {"date": "d2", "US": 1600.0}], 1.6)
    current = _version([{"date": "d0", "US": 1000.0},           # reset: d0 differs
                        {"date": "d1", "US": 1500.0}, {"date": "d2", "US": 1600.0}], 1.6)
    rows, skipped = bf.reconstruct([old_book, batched], current)
    # Two rows landed in one commit: neither rate is provably the one it was
    # valued at, so both are gaps rather than guesses.
    assert rows == []
    assert skipped == ["d0", "d1", "d2"]
