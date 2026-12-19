"""Live-book end-to-end verification (`trading_algo.verify`).

These tests pin the *detectors*, not the current state of the real books: each
one builds a minimal book exhibiting exactly one defect and asserts the matching
finding fires (and, just as importantly, that a clean book stays silent).
"""
from datetime import datetime

import pytest

from trading_algo import verify


NOW = datetime(2026, 7, 27)


def fx_book(trades, **over):
    state = {"account": "t", "currency": "AUD", "profile": "balanced",
             "bar": "1d", "initial_capital": 10_000.0, "equity": 10_000.0,
             "positions": {}, "last_bar_date": "2026-07-24", "trades": trades}
    state.update(over)
    return state


def equity_book(trades, sleeves, **over):
    state = {"account": "t", "base_currency": "AUD",
             "initial_capital_base": 10_000.0, "allocations": {"US": 1.0},
             "sleeves": sleeves, "trades": trades,
             "equity_history": [["2026-07-24", 10_000.0]],
             "fx_snapshot": {"USD": 1.5}}
    state.update(over)
    return state


def codes(findings):
    return {f.code for f in findings}


# ---------------------------------------------------------------------------
# REALISM
# ---------------------------------------------------------------------------
def test_weekend_fx_trade_is_flagged():
    """2026-07-04 is a Saturday — no venue was quoting EURUSD."""
    out = verify.check_market_hours("t", fx_book([
        {"date": "2026-07-04 03:00", "pair": "EURUSD", "price": 1.14,
         "target_weight": 0.2, "delta_weight": 0.2}]), "fx")
    assert codes(out) == {"closed-market-trade"}
    assert out[0].detail["by_symbol"] == {"EURUSD": 1}


def test_friday_after_the_fx_close_counts_as_closed():
    """FX settles into the weekend at ~22:00 UTC Friday; 2026-07-03 is a Friday."""
    out = verify.check_market_hours("t", fx_book([
        {"date": "2026-07-03 23:00", "pair": "EURUSD", "price": 1.14,
         "target_weight": 0.2, "delta_weight": 0.2}]), "fx")
    assert codes(out) == {"closed-market-trade"}


def test_crypto_may_trade_at_the_weekend():
    """Crypto genuinely is 24/7, so a Saturday BTC fill is not a defect."""
    out = verify.check_market_hours("t", fx_book([
        {"date": "2026-07-04 03:00", "pair": "BTCUSD", "price": 60_000.0,
         "target_weight": 0.2, "delta_weight": 0.2}]), "fx")
    assert out == []


def test_sunday_evening_reopen_is_allowed():
    """The FX week restarts ~22:00 UTC Sunday; 2026-07-05 is a Sunday."""
    out = verify.check_market_hours("t", fx_book([
        {"date": "2026-07-05 23:00", "pair": "EURUSD", "price": 1.14,
         "target_weight": 0.2, "delta_weight": 0.2}]), "fx")
    assert out == []


def test_reweighting_at_a_forward_filled_price_is_flagged():
    """Two weight changes at an identical price = spread paid for no exposure."""
    out = verify.check_dead_price("t", fx_book([
        {"date": "2026-07-06", "pair": "EURUSD", "price": 1.14,
         "target_weight": 0.20, "delta_weight": 0.20},
        {"date": "2026-07-07", "pair": "EURUSD", "price": 1.14,
         "target_weight": -0.10, "delta_weight": -0.30}]))
    assert codes(out) == {"dead-price-turnover"}
    assert out[0].detail["by_symbol"] == {"EURUSD": 1}


def test_a_moving_price_is_not_dead_price_turnover():
    out = verify.check_dead_price("t", fx_book([
        {"date": "2026-07-06", "pair": "EURUSD", "price": 1.14,
         "target_weight": 0.2, "delta_weight": 0.2},
        {"date": "2026-07-07", "pair": "EURUSD", "price": 1.15,
         "target_weight": 0.1, "delta_weight": -0.1}]))
    assert out == []


def test_fractional_shares_and_free_trades_break_the_invariants():
    """Invariants #4 (whole shares) and #2 (costs always on)."""
    book = equity_book([{"date": "2026-07-06", "region": "US", "ticker": "AAPL",
                         "side": "BUY", "shares": 2.5, "fill": 100.0,
                         "commission": 0.0, "stamp_duty": 0.0}], {})
    assert codes(verify.check_whole_shares("t", book)) == {"fractional-shares"}
    assert codes(verify.check_costs_charged("t", book)) == {"uncosted-trade"}


# ---------------------------------------------------------------------------
# RECONCILE
# ---------------------------------------------------------------------------
def test_ledger_replay_reproduces_a_consistent_sleeve():
    """10_000 AUD at 1.5 = 6_666.67 USD funded; buy 10 @ 100 + 1 fee."""
    sleeve = {"currency": "USD", "cash": 6_666.666666 - 1001.0,
              "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
          "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0}],
        {"US": sleeve}))
    assert out == []


def test_positions_that_the_ledger_cannot_explain_are_an_error():
    """A holding with no trade behind it means something wrote outside the ledger."""
    sleeve = {"currency": "USD", "cash": 6_666.666666, "positions": {"TSLA": 5.0}}
    out = verify.reconcile_equity("t", equity_book([], {"US": sleeve}))
    assert "position-mismatch" in codes(out)


def test_fx_weight_ledger_must_match_stored_positions():
    out = verify.reconcile_fx("t", fx_book(
        [{"date": "2026-07-06", "pair": "EURUSD", "price": 1.14,
          "target_weight": 0.25, "delta_weight": 0.25}],
        positions={"EURUSD": 0.10}))
    assert "weight-mismatch" in codes(out)


# ---------------------------------------------------------------------------
# LIVENESS
# ---------------------------------------------------------------------------
def test_funded_sleeve_that_never_traded_is_an_error():
    """The live `full` book's ASX sleeve: a third of the capital, zero trades."""
    book = equity_book([], {"ASX": {"currency": "AUD", "cash": 33_333.0,
                                    "positions": {}, "last_status": {}}},
                       allocations={"ASX": 1.0})
    assert "never-traded" in codes(verify.check_liveness("t", book, "equity", NOW))


def test_flat_sleeve_already_stamped_for_the_month_is_pinned():
    """`_should_rebalance` is False for the rest of the month, so it stays flat."""
    book = equity_book([{"date": "2026-07-01", "region": "US", "ticker": "SLV",
                         "side": "BUY", "shares": 3, "fill": 60.0,
                         "commission": 1.0, "stamp_duty": 0.0}],
                       {"US": {"currency": "USD", "cash": 600.0, "positions": {},
                               "last_rebalance_month": "2026-07",
                               "last_status": {"date": "2026-07-24",
                                               "status": "cash:idle"}}})
    assert "pinned-flat" in codes(verify.check_liveness("t", book, "equity", NOW))


def test_a_book_whose_bars_stopped_advancing_is_an_error():
    out = verify.check_liveness("t", fx_book([], last_bar_date="2026-06-01"),
                                "fx", NOW)
    assert "stale-book" in codes(out)


def test_a_sleeve_idle_for_weeks_is_surfaced():
    book = equity_book([{"date": "2026-05-01", "region": "US", "ticker": "SLV",
                         "side": "BUY", "shares": 3, "fill": 60.0,
                         "commission": 1.0, "stamp_duty": 0.0}],
                       {"US": {"currency": "USD", "cash": 600.0, "positions": {},
                               "last_status": {"date": "2026-07-24",
                                               "status": "cash:idle",
                                               "flat_since": "2026-05-02"}}})
    assert "idle-sleeve" in codes(verify.check_liveness("t", book, "equity", NOW))


# ---------------------------------------------------------------------------
# HORIZON
# ---------------------------------------------------------------------------
def test_round_trips_are_reconstructed_from_the_weight_ledger():
    trips = verify.round_trips(fx_book([
        {"date": "2026-07-06", "pair": "EURUSD", "price": 1.00,
         "target_weight": 0.25, "delta_weight": 0.25},
        {"date": "2026-07-10", "pair": "EURUSD", "price": 1.10,
         "target_weight": 0.0, "delta_weight": -0.25}]))
    assert len(trips) == 1
    sym, bars, gross, weight = trips[0]
    assert sym == "EURUSD"
    assert bars == pytest.approx(4.0)          # 4 daily bars
    assert gross == pytest.approx(0.10)        # long, +10%
    assert weight == pytest.approx(0.25)


def test_a_short_hold_against_a_long_signal_is_flagged():
    """`balanced` trades a ~57-bar breakout/momentum window; 1-bar holds don't
    give that signal a chance to resolve."""
    trades = []
    for i in range(6):
        trades += [
            {"date": f"2026-07-{2 * i + 1:02d}", "pair": "EURUSD", "price": 1.10,
             "target_weight": 0.2, "delta_weight": 0.2},
            {"date": f"2026-07-{2 * i + 2:02d}", "pair": "EURUSD", "price": 1.10,
             "target_weight": 0.0, "delta_weight": -0.2}]
    out = verify.check_horizon("t", fx_book(trades))
    assert "hold-shorter-than-signal" in codes(out)
    detail = next(f for f in out if f.code == "hold-shorter-than-signal").detail
    assert detail["horizon_bars"] == 57
    assert detail["median_bars"] == pytest.approx(1.0)


def test_horizon_check_is_silent_without_enough_round_trips():
    """Four round-trips is noise, not evidence."""
    assert verify.check_horizon("t", fx_book([
        {"date": "2026-07-01", "pair": "EURUSD", "price": 1.1,
         "target_weight": 0.2, "delta_weight": 0.2},
        {"date": "2026-07-02", "pair": "EURUSD", "price": 1.1,
         "target_weight": 0.0, "delta_weight": -0.2}])) == []


def test_intraday_profile_uses_its_own_shorter_horizon():
    """The horizon is read from the book's profile, not hardcoded."""
    assert verify.signal_horizon({"profile": "intraday"})[0] < \
           verify.signal_horizon({"profile": "balanced"})[0]


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------
def test_a_clean_book_produces_no_errors_or_warnings():
    book = fx_book([
        {"date": "2026-07-06", "pair": "EURUSD", "price": 1.10,
         "target_weight": 0.25, "delta_weight": 0.25},
        {"date": "2026-07-24", "pair": "EURUSD", "price": 1.15,
         "target_weight": 0.25, "delta_weight": 0.0}],
        positions={"EURUSD": 0.25})
    out = verify.verify_book("fx", "t", book, today=NOW)
    assert [f for f in out if f.level in (verify.ERROR, verify.WARN)] == []


def test_verify_all_reads_the_real_books_without_crashing():
    """Smoke test against whatever state is committed in the repo."""
    results = verify.verify_all()
    assert results, "no paper books discovered"
    for findings in results.values():
        for f in findings:
            assert f.level in (verify.ERROR, verify.WARN, verify.INFO)
            assert f.message


# --- ERROR findings must reach the alert channel ----------------------------
def test_error_findings_are_sent_to_the_alert_channel(monkeypatch):
    """An audit nobody reads is not an audit.

    `verify` already caught `never-traded: sleeve ASX` every day for 52 days and
    the FTSE cash discrepancy on the day of the phantom loss. Both went only to
    the GitHub run summary, which nobody opens. ERROR findings must route through
    the same `notifications` channel the drawdown breaker uses.
    """
    from trading_algo import notifications
    sent = []
    monkeypatch.setattr(notifications, "notify",
                        lambda ev, msg, **kw: sent.append((ev, msg, kw)))
    findings = {"equity:full": [
        verify.Finding(verify.ERROR, "equity:full", "never-traded", "sleeve ASX never traded"),
        verify.Finding(verify.WARN, "equity:full", "idle-sleeve", "in cash 52 days"),
    ]}

    verify.alert_on_errors(findings)

    assert len(sent) == 1, "exactly one alert — errors only, warnings stay quiet"
    ev, msg, kw = sent[0]
    assert "never-traded" in msg
    assert kw.get("level") == "alert"


def test_a_clean_audit_sends_nothing(monkeypatch):
    """No findings must mean no alert, or the channel becomes noise and is muted."""
    from trading_algo import notifications
    sent = []
    monkeypatch.setattr(notifications, "notify", lambda *a, **k: sent.append(a))

    verify.alert_on_errors({"equity:full": [
        verify.Finding(verify.WARN, "equity:full", "idle-sleeve", "in cash")]})

    assert sent == []


# ---------------------------------------------------------------------------
# AGEING — a fixed bug must not be re-reported forever
# ---------------------------------------------------------------------------
# The audit re-derives every book from its WHOLE trade ledger, so a defect fixed
# in July would keep firing as a fresh ERROR for the life of the book. That is
# how an alert channel gets muted, and it is why `--strict` could never be armed.
# Ageing is opt-in: the detector stays a pure detector unless given a clock.
AGE_NOW = datetime(2026, 9, 19)
OLD_SATURDAY = "2026-07-04 03:00"        # 77 days before AGE_NOW
RECENT_SATURDAY = "2026-09-12 03:00"     # 7 days before AGE_NOW


def _weekend_fill(stamp):
    return {"date": stamp, "pair": "EURUSD", "price": 1.14,
            "target_weight": 0.2, "delta_weight": 0.2}


def test_old_closed_market_fills_age_out_to_informational():
    out = verify.check_market_hours("t", fx_book([_weekend_fill(OLD_SATURDAY)]),
                                    "fx", AGE_NOW, 30)
    assert codes(out) == {"closed-market-trade-historical"}
    assert [f.level for f in out] == [verify.INFO]


def test_recent_closed_market_fills_still_error():
    out = verify.check_market_hours("t", fx_book([_weekend_fill(RECENT_SATURDAY)]),
                                    "fx", AGE_NOW, 30)
    assert codes(out) == {"closed-market-trade"}
    assert [f.level for f in out] == [verify.ERROR]


def test_recent_and_historical_are_reported_separately():
    out = verify.check_market_hours(
        "t", fx_book([_weekend_fill(OLD_SATURDAY),
                      _weekend_fill(RECENT_SATURDAY)]), "fx", AGE_NOW, 30)
    assert codes(out) == {"closed-market-trade", "closed-market-trade-historical"}
    by_code = {f.code: f for f in out}
    assert by_code["closed-market-trade"].detail["by_symbol"] == {"EURUSD": 1}
    assert by_code["closed-market-trade-historical"].detail["by_symbol"] == {"EURUSD": 1}


def test_ageing_is_off_unless_a_clock_is_supplied():
    """Without a clock the detector is a pure detector — every offender is an
    ERROR. This keeps the session-gate parity tests (test_sessions.py,
    test_fx_sessions.py) meaningful: they assert what the gate permits, not
    how old a ledger entry is."""
    out = verify.check_market_hours("t", fx_book([_weekend_fill(OLD_SATURDAY)]), "fx")
    assert codes(out) == {"closed-market-trade"}


# ---------------------------------------------------------------------------
# FLAT BY DESIGN — a regime-off sleeve is not a broken sleeve
# ---------------------------------------------------------------------------
# `never-traded` fired as an ERROR on the live ASX sleeve every day for 57 days
# while the sleeve was doing exactly what it is built to do: ^AXJO sat below its
# 200-day MA, so the regime filter de-risked to cash. The distinguishing
# evidence is whether the sleeve was EVALUATED (it has a last_rebalance_date)
# and, when recorded, WHY it came back flat (`last_flat_reason`).
FLAT_NOW = datetime(2026, 9, 19)


def _flat_sleeve(reason=None, evaluated=True):
    sleeve = {"currency": "AUD", "cash": 33_333.0, "positions": {},
              "last_status": {"date": "2026-09-18", "status": "cash:idle",
                              "positions": 0, "flat_since": "2026-09-14"}}
    if reason is not None:
        sleeve["last_flat_reason"] = reason
    if evaluated:
        sleeve["last_rebalance_date"] = "2026-09-15"
        sleeve["last_rebalance_month"] = "2026-09"
    return sleeve


def _flat_book(sleeve):
    return equity_book([], {"ASX": sleeve}, allocations={"ASX": 1.0},
                       equity_history=[["2026-09-18", 10_000.0]])


def _levels(out):
    return {f.code: f.level for f in out}


def test_regime_off_sleeve_is_informational_not_an_error():
    out = verify.check_liveness("full", _flat_book(_flat_sleeve("regime-off")),
                                "equity", FLAT_NOW)
    lv = _levels(out)
    assert lv.get("flat-by-design") == verify.INFO
    assert "never-traded" not in lv


def test_no_eligible_names_is_also_by_design():
    out = verify.check_liveness("full", _flat_book(_flat_sleeve("no-eligible-names")),
                                "equity", FLAT_NOW)
    lv = _levels(out)
    assert lv.get("flat-by-design") == verify.INFO
    assert "never-traded" not in lv


def test_data_quality_flat_is_still_an_error():
    """Every candidate frozen as untrustworthy means the FEED is broken —
    the one flat reason that must keep waking somebody up."""
    out = verify.check_liveness("full", _flat_book(_flat_sleeve("data-quality")),
                                "equity", FLAT_NOW)
    assert _levels(out).get("never-traded") == verify.ERROR


def test_evaluated_but_unexplained_flat_warns_rather_than_errors():
    """Books opened before `last_flat_reason` existed carry no reason. A
    last_rebalance_date still proves the machinery RAN and chose cash, so this
    is a WARN, and self-heals to INFO at the next rebalance."""
    out = verify.check_liveness("full", _flat_book(_flat_sleeve(None)),
                                "equity", FLAT_NOW)
    assert _levels(out).get("never-traded") == verify.WARN


def test_a_sleeve_that_was_never_evaluated_is_an_error():
    """No last_rebalance_date = the sleeve has never been through a rebalance
    at all. That is broken plumbing, not a market judgement."""
    out = verify.check_liveness(
        "full", _flat_book(_flat_sleeve(None, evaluated=False)), "equity", FLAT_NOW)
    assert _levels(out).get("never-traded") == verify.ERROR


# ---------------------------------------------------------------------------
# STAGED — a decision waiting for its next-close fill is not a fault
# ---------------------------------------------------------------------------
# Paper books decide at one close and fill at the next, so the run that DECIDES
# leaves a funded sleeve with no trades and no positions — only a staged
# `pending_target`. That is the designed execution lag, and `verify` runs after
# every scheduled paper run behind a strict gate.
def _staged_book():
    sleeve = {"currency": "USD", "cash": 6_666.67, "positions": {},
              "last_rebalance_month": "2026-07", "last_rebalance_date": None,
              "pending_target": {"date": "2026-07-24",
                                 "weights": {"AAPL": 0.5}, "frozen": []},
              "last_status": {"date": "2026-07-24", "status": "rebalanced",
                              "positions": 0, "flat_since": None}}
    return equity_book([], {"US": sleeve})


def test_a_staged_target_is_neither_a_position_nor_a_trade():
    assert verify.reconcile_equity("t", _staged_book()) == []


def test_a_sleeve_awaiting_its_first_fill_is_not_never_traded():
    lv = _levels(verify.check_liveness("t", _staged_book(), "equity", NOW))
    assert lv.get("awaiting-fill") == verify.INFO
    assert "never-traded" not in lv
    assert "pinned-flat" not in lv


def test_a_staged_exit_still_leaves_a_flat_sleeve_pinned():
    """Only a staged BUY is about to change a flat sleeve. An empty staged target
    leaves it flat, so the calendar pin is still real."""
    book = _staged_book()
    book["sleeves"]["US"]["pending_target"]["weights"] = {}
    book["trades"] = [{"date": "2026-07-01", "region": "US", "ticker": "SLV",
                       "side": "BUY", "shares": 3, "fill": 60.0,
                       "commission": 1.0, "stamp_duty": 0.0}]
    assert "pinned-flat" in codes(verify.check_liveness("t", book, "equity", NOW))


def test_the_audit_reads_a_real_staged_book_as_waiting_not_broken(
        tmp_path, monkeypatch, paper_cycle):
    """End to end on a book `paper_trade` actually wrote: no ERROR or WARN on
    the run that decides, and once it fills the ledger still explains it."""
    from trading_algo import paper_trade as pt
    monkeypatch.setattr(pt, "STATE_DIR", str(tmp_path))
    pt.init_account("t", capital=300_000, synthetic=True, allocations={"US": 1.0})
    for _ in range(2):                                 # decided, then filled
        state = paper_cycle("t", sessions=1)
        today = datetime.fromisoformat(state["equity_history"][-1][0])
        found = verify.verify_book("equity", "t", state, today=today)
        assert [(f.level, f.code) for f in found
                if f.level in (verify.ERROR, verify.WARN)] == []


# ---------------------------------------------------------------------------
# CASH — replayed from the cash the sleeve was opened with
# ---------------------------------------------------------------------------
_BUY_10 = {"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
           "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0}


def test_a_moved_exchange_rate_is_not_missing_cash():
    """Opened at 1.5 (6_666.67 USD); the dollar has since moved to 1.6. No cash
    left the book, so the audit must not say it did."""
    sleeve = {"currency": "USD", "opening_cash": 6_666.666666,
              "cash": 6_666.666666 - 1001.0, "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [_BUY_10], {"US": sleeve}, fx_snapshot={"USD": 1.6}))
    assert out == []


def test_small_missing_cash_is_caught_once_the_opening_cash_is_recorded():
    """5 USD gone from 5_665 is inside the old 2% allowance, which only existed
    to absorb the exchange rate. With the opening cash known, nothing hides it."""
    sleeve = {"currency": "USD", "opening_cash": 6_666.666666,
              "cash": 6_666.666666 - 1001.0 - 5.0, "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book([_BUY_10], {"US": sleeve}))
    assert codes(out) == {"cash-drift"}


def test_a_book_with_recorded_opening_cash_needs_no_rate_to_be_checked():
    sleeve = {"currency": "USD", "opening_cash": 6_666.666666,
              "cash": 6_666.666666 - 1001.0, "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [_BUY_10], {"US": sleeve}, fx_snapshot={}))
    assert out == []


# ---------------------------------------------------------------------------
# DIVIDENDS — a DIV ledger row moves cash and is not a fill
# ---------------------------------------------------------------------------
def test_a_dividend_credits_cash_without_changing_the_position():
    """10_000 AUD at 1.5 = 6_666.67 USD funded; buy 10 @ 100 + 1 fee, then a
    50c dividend on all 10 shares."""
    sleeve = {"currency": "USD", "cash": 6_666.666666 - 1001.0 + 5.0,
              "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
          "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0},
         {"date": "2026-07-20", "region": "US", "ticker": "AAPL", "side": "DIV",
          "shares": 10, "fill": 0.5, "commission": 0.0, "stamp_duty": 0.0}],
        {"US": sleeve}))
    assert out == []


def test_a_dividend_is_not_an_uncosted_trade():
    """Invariant #2 is about fills. A dividend has no commission because nothing
    was traded."""
    book = equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
          "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0},
         {"date": "2026-07-20", "region": "US", "ticker": "AAPL", "side": "DIV",
          "shares": 10, "fill": 0.5, "commission": 0.0, "stamp_duty": 0.0}], {})
    assert verify.check_costs_charged("t", book) == []


def test_a_dividend_is_not_a_fill_to_the_realism_checks():
    """A Yahoo ex-date on a session the calendar calls shut (2026-07-04 is a
    Saturday) would otherwise be a closed-market ERROR — and verify's strict
    gate runs after every scheduled paper run, so one dividend could fail the
    job. Nor is a DIV row's share count an order size the whole-share rule
    governs. `check_dead_price` reads only FX weight rows (`pair`,
    `delta_weight`), so a DIV row is already silent there; pinned here."""
    div = {"date": "2026-07-04", "region": "US", "ticker": "AAPL",
           "side": "DIV", "shares": 10.5, "fill": 0.5, "commission": 0.0,
           "stamp_duty": 0.0}
    book = equity_book([div, dict(div)], {})
    assert verify.check_market_hours("t", book, "equity") == []
    assert verify.check_whole_shares("t", book) == []
    assert verify.check_dead_price("t", book) == []

def test_a_new_cash_event_replays_without_a_reader_edit(monkeypatch):
    """Cash events are defined once (`pnl.CASH_EVENTS`). Task 12's interest
    rows join that set and must replay as cash, not as a SELL of a ticker
    nobody holds — with no edit to the replay."""
    from trading_algo import pnl

    monkeypatch.setattr(pnl, "CASH_EVENTS", pnl.CASH_EVENTS | {"INT"})
    sleeve = {"currency": "USD", "cash": 6_666.666666 - 1001.0 + 2.5,
              "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
          "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0},
         {"date": "2026-07-20", "region": "US", "ticker": "CASH", "side": "INT",
          "shares": 1, "fill": 2.5, "commission": 0.0, "stamp_duty": 0.0}],
        {"US": sleeve}))
    assert out == []

def test_a_short_pays_its_dividend_in_the_replay():
    """A short OWES the dividend: its DIV row carries the signed share count,
    so the replay's `shares * fill` comes out negative. 150 AUD at 1.5 = 100
    USD funded; short 50 @ 20 (+1,000, 1 fee), then 2.00 a share owed on the
    50 short = -100. A replay that credited it (+100) is 200 out, well past
    the 2% cash tolerance; one that moved the short is a position mismatch."""
    sleeve = {"currency": "USD", "cash": 100.0 + 1_000.0 - 1.0 - 100.0,
              "positions": {"BBB": -50.0}}
    out = verify.reconcile_equity("t", equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "BBB", "side": "SELL",
          "shares": 50, "fill": 20.0, "commission": 1.0, "stamp_duty": 0.0},
         {"date": "2026-07-20", "region": "US", "ticker": "BBB", "side": "DIV",
          "shares": -50, "fill": 2.0, "commission": 0.0, "stamp_duty": 0.0}],
        {"US": sleeve}, initial_capital_base=150.0))
    assert out == []


def test_a_cash_event_does_not_make_a_never_traded_sleeve_traded(monkeypatch):
    """`never-traded` asks whether the sleeve EXECUTED anything. Task 12's
    interest accrues on a funded sleeve that has never bought a share, and an
    interest row read as a trade hid the ERROR: [('ERROR', 'never-traded')]
    became []."""
    from trading_algo import pnl

    monkeypatch.setattr(pnl, "CASH_EVENTS", pnl.CASH_EVENTS | {"INT"})
    book = equity_book(
        [{"date": "2026-07-20", "region": "ASX", "ticker": "CASH", "side": "INT",
          "shares": 1, "fill": 12.5, "commission": 0.0, "stamp_duty": 0.0}],
        {"ASX": {"currency": "AUD", "cash": 33_345.5, "positions": {},
                 "last_status": {}}},
        allocations={"ASX": 1.0})
    found = verify.check_liveness("t", book, "equity", NOW)
    assert [(f.level, f.code) for f in found if f.code == "never-traded"] == [
        ("ERROR", "never-traded")]


# ---------------------------------------------------------------------------
# INTEREST — an INT ledger row moves cash and is not a fill
# ---------------------------------------------------------------------------
def test_accrued_interest_is_not_an_unledgered_write():
    """Interest accrues straight to cash with no counterparty trade, recorded
    as an INT row (`pnl.INTEREST`, shares 1 x fill = the credit). The replay
    must add it back as cash — not read it as a SELL of a ticker called CASH
    (position-mismatch) — or a correctly credited book looks like something
    wrote outside the ledger."""
    sleeve = {"currency": "USD", "cash": 6_666.666666 - 1001.0 + 500.0,
              "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
          "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0},
         {"date": "2026-07-20", "region": "US", "ticker": "CASH", "side": "INT",
          "shares": 1, "fill": 500.0, "commission": 0.0, "stamp_duty": 0.0,
          "currency": "USD"}],
        {"US": sleeve}))
    assert out == []


def test_interest_is_not_a_fill_to_the_realism_checks():
    """Interest accrues on the bar's date, which a Saturday-stamped bar would
    make a closed-market ERROR, and it has no commission because nothing was
    traded. Neither is an order."""
    row = {"date": "2026-07-04", "region": "US", "ticker": "CASH", "side": "INT",
           "shares": 1, "fill": 2.5, "commission": 0.0, "stamp_duty": 0.0}
    book = equity_book([row, dict(row)], {})
    assert verify.check_market_hours("t", book, "equity") == []
    assert verify.check_costs_charged("t", book) == []
    assert verify.check_whole_shares("t", book) == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.5, 0.0])
def test_an_unusable_rate_is_reported_never_silently_reconciled(bad):
    """A NaN rate made `funded` NaN, so `drift > tolerance` was False and the
    cash check switched itself off without a word; +inf funded 0 and a
    negative rate funded a negative sleeve. Each is no rate, and the replay
    says so (`fx.valid_rate`, the one rule)."""
    sleeve = {"currency": "USD", "cash": 6_666.666666 - 1001.0,
              "positions": {"AAPL": 10.0}}
    out = verify.reconcile_equity("t", equity_book(
        [{"date": "2026-07-06", "region": "US", "ticker": "AAPL", "side": "BUY",
          "shares": 10, "fill": 100.0, "commission": 1.0, "stamp_duty": 0.0}],
        {"US": sleeve}, fx_snapshot={"USD": bad}))
    assert [(f.level, f.code) for f in out] == [(verify.WARN, "no-fx-rate")]


def test_sleeve_findings_name_their_sleeve():
    """The home screen tells a new problem from a known one by (book, code,
    subject); a sleeve-level finding must say WHICH sleeve in data, not only in
    its wording (which changes daily: "77 days" -> "78 days")."""
    state = {
        "allocations": {"ASX": 0.33}, "trades": [],
        "equity_history": [["2026-10-09", 100_000.0]],
        "sleeves": {"ASX": {
            "cash": 33_333.33, "currency": "AUD", "positions": {},
            "last_rebalance_month": "2026-10",
            "last_status": {"date": "2026-10-09", "status": "cash:idle",
                            "flat_since": "2026-07-24"}}},
    }
    found = verify.check_liveness("full", state, "equity", datetime(2026, 10, 9))
    by_code = {f.code: f for f in found}
    assert {"idle-sleeve", "pinned-flat", "never-traded"} <= set(by_code)
    for code in ("idle-sleeve", "pinned-flat", "never-traded"):
        assert by_code[code].detail["subject"] == "ASX"


def test_pair_findings_name_their_pair():
    state = {"trades": [{"date": "2026-10-09", "pair": "EURUSD",
                         "target_weight": 0.2}], "positions": {}}
    found = verify.reconcile_fx("matt", state)
    assert [(f.code, f.detail["subject"]) for f in found] == [
        ("missing-position", "EURUSD")]


def test_weight_mismatch_names_its_pair():
    state = {"trades": [{"date": "2026-10-09", "pair": "EURUSD",
                         "target_weight": 0.2}], "positions": {"EURUSD": 0.1}}
    found = verify.reconcile_fx("matt", state)
    assert [(f.code, f.detail["subject"]) for f in found] == [
        ("weight-mismatch", "EURUSD")]


def test_two_sleeves_with_the_same_problem_have_distinct_subjects():
    """Without a subject both would share the key `book|code|` and the second
    could never show as new."""
    state = {"sleeves": {"FTSE": {"currency": "GBP", "cash": 1.0, "positions": {}},
                         "US": {"currency": "USD", "cash": 1.0, "positions": {}}},
             "allocations": {"FTSE": 0.5, "US": 0.5}, "initial_capital_base": 1000.0,
             "fx_snapshot": {}, "trades": []}
    found = verify.reconcile_equity("full", state)
    assert sorted((f.code, f.detail["subject"]) for f in found) == [
        ("no-fx-rate", "FTSE"), ("no-fx-rate", "US")]


@pytest.mark.parametrize("extra", [
    {"last_flat_reason": "regime-off", "last_rebalance_date": "2026-10-01"},
    {"last_flat_reason": "data-quality", "last_rebalance_date": "2026-10-01"},
    {},                                           # never evaluated
    {"last_rebalance_date": "2026-10-01"},        # evaluated, no reason recorded
])
def test_every_never_traded_grade_names_its_sleeve(extra):
    sleeve = {"cash": 1.0, "currency": "AUD", **extra}
    found = verify._never_traded_finding("full", "ASX", sleeve, 0.33)
    assert found.detail["subject"] == "ASX"


def test_dead_price_counts_recent_changes_without_changing_the_finding():
    trades = [
        {"date": "2026-08-01", "pair": "EURUSD", "price": 1.1, "delta_weight": 0.1},
        {"date": "2026-08-02", "pair": "EURUSD", "price": 1.1, "delta_weight": 0.1},   # old
        {"date": "2026-10-10", "pair": "EURUSD", "price": 1.2, "delta_weight": 0.1},
        {"date": "2026-10-11", "pair": "EURUSD", "price": 1.2, "delta_weight": -0.1},  # recent
    ]
    found = verify.check_dead_price("t", {"trades": trades}, datetime(2026, 10, 13))
    assert len(found) == 1
    f = found[0]
    assert f.level == verify.WARN and f.code == "dead-price-turnover"
    assert f.detail["by_symbol"] == {"EURUSD": 2} and f.detail["recent"] == 1
    assert f.message.startswith("2 position changes")
