"""Persistent multi-account FX paper-trading book.

Each account is an isolated book — persisted as a row in a SQLite store
(``fx_books.db``) with an ``fx_state_{account}.json`` copy dual-written as a
fallback — so the account holder and their partner — or any number of books —
run independently with their own capital, risk profile and history. No broker
connection required.

A *position* is a signed weight (fraction of equity); the book is marked to
market each run from the move in each pair since the last close, accrues
overnight carry, then rebalances toward fresh targets from the shared
`fx_strategy.compute_targets` (the same function the backtest uses), crossing
half the dealing spread on every weight change. A peak-to-trough drawdown
breaker flattens the book and sits out a cooldown, matching the backtest.

Usage
-----
    python -m trading_algo.forex.paper --init                 # open matt + partner
    python -m trading_algo.forex.paper --account matt         # daily update
    python -m trading_algo.forex.paper --status --account matt
    python -m trading_algo.forex.paper --compare matt partner
    (append --synthetic to run fully offline)
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os

import numpy as np
import pandas as pd

from .. import metrics
from .. import notifications
from .. import risk_breaker
from .. import storage
from . import bar_quality
from . import explain
from . import feeds
from . import fx_config as cfg
from . import fx_data
from . import fx_data_quality
from . import fxconv
from . import marks
from . import pairs
from . import position_policy
from . import sessions
from .agents import AgentPool
from .fx_config import FXParams, profile
from .pairs import DEFAULT_UNIVERSE, get_pair

STATE_DIR = os.environ.get("FX_STATE_DIR") or os.path.join(
    os.path.dirname(__file__), "..", "..", "state")
_DUST = 1e-4   # drop near-zero weights


def guard_synthetic_state_dir(synthetic: bool) -> None:
    """Refuse to write synthetic results over the live paper books.

    `--synthetic` is a PIPELINE test (invariant #5), but nothing stopped it
    writing to the default state directory: running
    `forex.engine --once --synthetic` locally overwrote all four live books with
    synthetic results, and only `git checkout -- state/` recovered them.
    `--init` has refused to destroy a live book since C2; this is the same
    protection for the synthetic path.

    An explicitly-set FX_STATE_DIR is treated as the operator meaning it — that
    is how CI runs a synthetic dispatch, and how a local scratch run should be
    done. Only the implicit default is refused.
    """
    if not synthetic or os.environ.get("FX_STATE_DIR"):
        return
    raise SystemExit(
        "refusing to write synthetic results into the live state directory:\n"
        f"    {os.path.abspath(STATE_DIR)}\n"
        "  --synthetic is a pipeline test (invariant #5) and must not overwrite\n"
        "  live paper books. Re-run with an explicit scratch directory, e.g.\n"
        "    FX_STATE_DIR=/tmp/fx-scratch python -m trading_algo.forex.engine "
        "--once --synthetic")


# SQLite is the source of truth (atomic, durable, lock-safe); the per-account
# JSON file is dual-written as a fallback so dashboards / CI globs keep working.
# See trading_algo/storage.py and BACKLOG.md.
def _db_path() -> str:
    return os.path.join(STATE_DIR, "fx_books.db")


def _state_file(account: str) -> str:
    return os.path.join(STATE_DIR, f"fx_state_{account}.json")


def account_exists(account: str) -> bool:
    return storage.db_has(_db_path(), account) or os.path.exists(_state_file(account))


def load_state(account: str) -> dict:
    state = storage.db_load(_db_path(), account)
    if state is not None:
        return state
    # Fallback: a book created before the DB existed still lives in JSON only.
    path = _state_file(account)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    raise SystemExit(f"No FX account '{account}'. Run --init first.")


def save_state(account: str, state: dict) -> None:
    storage.db_save(_db_path(), account, state)
    storage.atomic_write_json(_state_file(account), state)


def ml_pool(models_dir: str | None = None) -> "AgentPool":
    """Build an AgentPool that includes the trained NeuralAgent if a model exists,
    else the five technical agents only. Lets paper trading opt into the DL layer."""
    from . import promotion
    from .ml_agent import ModelBundle, default_neural_agents
    md = models_dir or os.path.join(os.path.dirname(__file__), "models")
    path = os.path.join(md, "neural_sharpe.json")
    if not os.path.exists(path):
        print("  (no trained model found — using the 5 technical agents only)")
        return AgentPool(max_workers=1)

    bundle = ModelBundle.load(path)
    # The model carries its own out-of-sample grade; this is the one place that
    # reads it. Without this check a model is trusted for being the most recent
    # file on disk, which is how a measured -0.62 Sharpe agent traded the live
    # books for weeks. See forex/promotion.py.
    ok, reason = promotion.clears_floor((bundle.meta or {}).get("evaluation"))
    if not ok:
        # Printed, not alerted. A refusal is the gate working correctly, and it
        # will recur on every run until the model is retrained — alerting daily
        # that nothing is wrong is how a channel gets muted, and then the next
        # real alert is invisible. `verify` covers the persistent-problem case.
        print(f"  ⛔ deep-learning agent REFUSED — {reason}")
        print("  (using the 5 technical agents only)")
        return AgentPool(max_workers=1)

    print(f"  using deep-learning agent from {path} ({reason})")
    return AgentPool(default_neural_agents(bundle), max_workers=1)


_ML_POOL: AgentPool | None = None


def _cached_ml_pool() -> "AgentPool":
    """Memoized ml_pool() so run_all loads the trained model once per process."""
    global _ML_POOL
    if _ML_POOL is None:
        _ML_POOL = ml_pool()
    return _ML_POOL


_CHAMPION_POOLS: dict[str, "AgentPool"] = {}


def champion_pool(account: str) -> "AgentPool":
    """Build an AgentPool with the stable core (5 hand-written agents) plus this
    account's auto-promoted swarm champions. Lets paper trading opt into the
    evolutionary layer, mirroring ml_pool's opt-in DL layer."""
    from .champions import champions_agents
    return AgentPool(champions_agents(account), max_workers=1)


def _cached_champion_pool(account: str) -> "AgentPool":
    """Memoized champion_pool() so run_all loads each account's roster once per
    process (per-account, unlike the single shared ML pool)."""
    if account not in _CHAMPION_POOLS:
        _CHAMPION_POOLS[account] = champion_pool(account)
    return _CHAMPION_POOLS[account]


def list_accounts() -> list[str]:
    out = set(storage.db_accounts(_db_path()))
    if os.path.isdir(os.path.abspath(STATE_DIR)):
        for fn in os.listdir(os.path.abspath(STATE_DIR)):
            if fn.startswith("fx_state_") and fn.endswith(".json"):
                out.add(fn[len("fx_state_"):-len(".json")])
    return sorted(out)


# ---------------------------------------------------------------------------
# Data / params helpers
# ---------------------------------------------------------------------------
def _params(state: dict) -> FXParams:
    return cfg.account_params(state.get("account"), state.get("profile", "balanced"))


def _panel(symbols: list[str], synthetic: bool, interval: str = "1d",
           source: str = "yahoo", exchange: str | None = None,
           min_bars: int | None = None):
    """Aligned OHLC panel from any data source (see feeds.SOURCES). `min_bars`
    bounds the daily fetch to the strategy's warm-up need (see feeds.load)."""
    return feeds.load(symbols, synthetic=synthetic, interval=interval,
                      source=source, exchange=exchange, use_cache=False,
                      min_bars=min_bars)


def _bar_key(ts, interval: str) -> str:
    """Bar identifier — date for daily (unchanged), timestamp for intraday."""
    return ts.strftime("%Y-%m-%d") if interval in ("1d", "B") else ts.strftime("%Y-%m-%d %H:%M")


def _sign(x: float) -> int:
    return 1 if x > 0 else (-1 if x < 0 else 0)


def _stamp_bar_quality(rationale: dict[str, dict], close_only: set) -> dict[str, dict]:
    """Label decisions that were made on close-only bars (a no-op if none were).

    `explain` publishes its readings as ``adx`` / ``donchian_hi`` / ``donchian_lo``
    and prints a "trending"/"ranging" verdict. On bars with no intrabar range
    those are close-derived quantities wearing range-based names — and the
    decision book is exactly what a human reads to LEARN why the system acted, so
    an unqualified "ADX 18, ranging" there would be the same silent substitution
    this gate exists to prevent. Only `close_only_signals="allow"` gets this far
    with a close-only instrument still in the panel.
    """
    for sym in close_only:
        why = rationale.get(sym)
        if not isinstance(why, dict):
            continue
        why["bar_quality"] = "close_only"
        why["indicator_basis"] = {"adx": "close-to-close (no intrabar range)",
                                  "atr": "abs(delta close)",
                                  "donchian": "channel of closes"}
        if why.get("text"):
            why["text"] += (" NOTE: this instrument's bars are close-only (one "
                            "observed price per bar), so the ADX / ATR / Donchian "
                            "readings above are close-derived, not range-derived.")
    return rationale


def _accrue_cumulative(state: dict, bar_date: str, prev_equity: float,
                       marked: float, pnl_by_pair: dict[str, float],
                       carry_by_pair: dict[str, float],
                       cost_by_pair: dict[str, float]) -> None:
    """Accumulate this bar's P&L in the ACCOUNT CURRENCY into ``state["cumulative"]``.

    The book marks multiplicatively in *fractions of equity*, so the only place
    the money amounts exist is here, one bar at a time::

        equity_final = prev + prev*pnl_frac + prev*carry_frac - marked*cost_frac

    Summing those three terms bar by bar gives an EXACT decomposition of the
    book's P&L into price (incl. FX translation), carry/financing and spread —
    total and per instrument. Nothing else can produce it: carry accrues on
    whatever was held per bar and is unrecoverable from the trades log, which is
    why ``fx_pnl``'s weight-lot ledger reports carry from this accumulator
    instead of reconstructing it.

    ``from``/``start_equity`` mark where accumulation began. For a book opened
    after this shipped that is inception, so
    ``equity - start_equity == price_pnl + carry - cost`` holds over the book's
    whole life; a book that predates it simply reports "tracked since" that bar.
    Full float precision is kept on purpose — rounding every bar would drift.
    """
    cum = state.get("cumulative")
    if not isinstance(cum, dict) or "from" not in cum:
        cum = {"from": bar_date, "start_equity": float(prev_equity),
               "price_pnl": 0.0, "carry": 0.0, "cost": 0.0, "by_pair": {}}
    by_pair = cum.setdefault("by_pair", {})

    def leg(sym: str) -> dict:
        return by_pair.setdefault(sym, {"pnl": 0.0, "carry": 0.0, "cost": 0.0})

    for sym, frac in pnl_by_pair.items():
        v = frac * prev_equity
        cum["price_pnl"] += v
        leg(sym)["pnl"] += v
    for sym, frac in carry_by_pair.items():
        v = frac * prev_equity
        cum["carry"] += v
        leg(sym)["carry"] += v
    for sym, frac in cost_by_pair.items():
        v = frac * marked
        cum["cost"] += v
        leg(sym)["cost"] += v
    cum["to"] = bar_date
    cum["bars"] = int(cum.get("bars", 0)) + 1
    state["cumulative"] = cum


# ---------------------------------------------------------------------------
# Account lifecycle
# ---------------------------------------------------------------------------
def init_account(account: str, capital: float, profile_name: str,
                 symbols: list[str] | None = None,
                 currency: str = cfg.ACCOUNT_CURRENCY, source: str = "yahoo",
                 bar: str = "1d", force: bool = False,
                 close_only_signals: str | None = None) -> None:
    if account_exists(account) and not force:
        print(f"  account '{account}' already exists — skipping (use --force to reset)")
        return
    profile(profile_name)  # validate
    syms = list(symbols or DEFAULT_UNIVERSE)
    state = {
        "account": account,
        "currency": currency,
        "profile": profile_name,
        "source": source,
        "bar": bar,                          # the book's own data cadence
        # An explicit universe is LOCKED: run_once won't merge in the default
        # FX+crypto instruments (a stocks/bonds book must stay stocks/bonds).
        "universe_locked": symbols is not None,
        "symbols": syms,
        "initial_capital": float(capital),
        "equity": float(capital),
        "positions": {},
        "last_close": {},
        "last_bar_date": None,
        "peak_equity": float(capital),
        "risk_halted": False,
        "halt_cooldown": 0,
        "trades": [],
        "equity_history": [],
    }
    # Per-book override of the profile's close-only policy. Stored ONLY when the
    # caller asked for one, so a book with no key inherits `FXParams` (refuse)
    # and the knob is visible in the state file a human can read.
    if close_only_signals is not None:
        state["close_only_signals"] = bar_quality.check_policy(close_only_signals)
    save_state(account, state)
    print(f"  FX account '{account}' opened: {capital:,.0f} {currency} "
          f"[{profile_name}] over {len(syms)} instruments "
          f"(source: {source})")


def init_defaults(synthetic: bool, force: bool = False) -> None:
    """Open every ready-to-run book from config (matt, partner, daytrader,
    multiasset) — each with its own capital / profile / universe / bar / source."""
    for name, spec in cfg.ACCOUNTS.items():
        init_account(name, spec["capital"], spec["profile"],
                     symbols=spec.get("symbols"), bar=spec.get("bar", "1d"),
                     source=spec.get("source", "yahoo"),
                     close_only_signals=spec.get("close_only_signals"),
                     force=force)


# ---------------------------------------------------------------------------
# Daily run
# ---------------------------------------------------------------------------
def _apply_band(positions: dict[str, float], target: pd.Series,
                p: FXParams, frozen: set[str] | None = None,
                bars_held: dict[str, int] | None = None,
                force_flat: bool = False) -> dict[str, float]:
    """Settle targets into the book to hold, via the shared position policy.

    The rule itself (no-churn band, entry/exit hysteresis, minimum hold) lives in
    `position_policy.settle` — the ONE copy the backtester also runs, so live and
    simulated turnover cannot drift apart. This wrapper only adds the live book's
    dust filter.
    """
    new = position_policy.settle(positions, target, p, bars_held=bars_held,
                                 frozen=frozen, force_flat=force_flat)
    return {k: v for k, v in new.items() if abs(v) > _DUST}


def run_once(account: str, synthetic: bool = False,
             pool: AgentPool | None = None, interval: str | None = None,
             source: str | None = None, exchange: str | None = None,
             use_ml: bool = False, use_champions: bool = False) -> None:
    # Hold an exclusive per-account lock across the whole load -> mutate -> save
    # cycle so a manual run and the scheduler can't interleave and clobber each
    # other's writes (SQLite makes each commit atomic but not the RMW cycle; see
    # storage.account_lock). The lock sits alongside the state it guards.
    with storage.account_lock(account, lock_dir=os.path.abspath(STATE_DIR)):
        _run_once_locked(account, synthetic, pool=pool, interval=interval,
                         source=source, exchange=exchange, use_ml=use_ml,
                         use_champions=use_champions)


def _run_once_locked(account: str, synthetic: bool = False,
                     pool: AgentPool | None = None, interval: str | None = None,
                     source: str | None = None, exchange: str | None = None,
                     use_ml: bool = False, use_champions: bool = False) -> None:
    state = load_state(account)
    p = _params(state)
    # --- ML / champions gate (the ONE mechanism pinning these pools to their
    # training/promotion set) ------------------------------------------------
    # Both the NeuralAgent and the swarm champion roster are scored on DAILY
    # bars of the default FX+crypto universe, so with use_champions=True (or
    # use_ml=True) they only ever apply to daily-bar books with the unlocked
    # default universe. Gated-out books (daytrader: 60m bars; multiasset:
    # universe_locked) keep the CALLER's technical pool — never a fresh
    # default when a pool was supplied, so --workers is always honored —
    # which makes daytrader's 23:00 bar identical regardless of whether
    # fx-paper or day-paper advances it (last_bar_date dedup then makes the
    # loser a no-op). With both flags False (the default) the caller's
    # explicit pool is used unconditionally. Champions take priority over ML
    # when both are requested for the same book.
    technical_pool = pool          # may be None -> downstream module default
    if use_champions and state.get("bar", "1d") in ("1d", "B") \
            and not state.get("universe_locked"):
        pool = _cached_champion_pool(account)
    elif (use_ml and state.get("bar", "1d") in ("1d", "B")
            and not state.get("universe_locked")):
        pool = _cached_ml_pool()
    else:
        pool = technical_pool
    # Per-book cadence: explicit CLI override, else the book's own stored bar
    # (daytrader = 60m, everything else daily).
    interval = interval or state.get("bar") or "1d"
    # Resolve the data source: explicit CLI override, else the book's own stored
    # source (defaults to yahoo). `--exchange` implies crypto (back-compat).
    src = feeds.resolve_source(source if source is not None
                               else state.get("source", "yahoo"), exchange)
    # `auto` routes per symbol but trades the same default universe as `yahoo`
    # (that universe is precisely the one no single provider can serve), so it
    # must pick up newly-added instruments the same way.
    if src in ("yahoo", feeds.AUTO) and not state.get("universe_locked"):
        # Pick up any newly-added instruments (e.g. crypto) without losing history.
        symbols = list(dict.fromkeys([*state.get("symbols", []), *DEFAULT_UNIVERSE]))
    else:
        symbols = list(state.get("symbols") or [])  # locked/non-default books trade their own
    state["symbols"] = symbols
    state["source"] = src
    from .fx_strategy import min_history
    panel = _panel(symbols, synthetic, interval, source=src, exchange=exchange,
                   min_bars=min_history(p) + 5)
    if not panel:
        print(f"  [{account}] no market data available — skipping.")
        return

    px = fx_data.closes(panel)
    bar_date = _bar_key(px.index[-1], interval)
    px_last = px.iloc[-1]

    # --- data-quality gate (BEFORE compute_targets) -----------------------
    # fx_data._align outer-joins + forward-fills, so a delisted/frozen pair has
    # its last close carried forward indefinitely. Trim such names from the
    # candidate universe so the single weight function never scores them and they
    # never sit in the target book at a stale mark (invariant #3: trims the set,
    # never re-weights). Conservative thresholds keep a quiet FX weekend clean.
    #
    # `assess_panel` (not `assess`) because the closes alone cannot reveal the
    # OTHER way a feed corrupts signals: bars with no intrabar range. A
    # close-only source (an ECB daily fixing) has perfectly healthy closes and no
    # high/low, which leaves ADX/ATR/Donchian computing a different statistic
    # under the same name. `refuse` (the default) raises here — before any
    # marking is persisted and before compute_targets is reached.
    policy = bar_quality.check_policy(state.get("close_only_signals")
                                      or p.close_only_signals)
    dq = fx_data_quality.assess_panel(panel, policy=policy, closes=px)
    if dq.close_only and policy == bar_quality.ALLOW:
        detail = ", ".join(sorted(dq.close_only))
        print(f"  [{account}] ⚠ bar quality: {detail} are CLOSE-ONLY "
              f"(no intrabar range) and close_only_signals='allow' — ADX/ATR/"
              f"Donchian below are close-derived, not range-derived.")
        notifications.notify(
            "fx_bar_quality",
            f"[{account}] trading on close-only bars (degraded ADX/ATR/Donchian): "
            f"{detail}", level="warning", account=account,
            close_only=sorted(dq.close_only), policy=policy)

    def acknowledge():
        """Scope the close-only opt-in to the decision itself, never wider."""
        if dq.close_only and policy == bar_quality.ALLOW:
            return bar_quality.allow_close_only()
        return contextlib.nullcontext()

    if dq.excluded:
        detail = ", ".join(f"{s} ({dq.reasons[s]})" for s in sorted(dq.excluded))
        print(f"  [{account}] data-quality: freezing {detail}")
        notifications.notify(
            "fx_data_quality",
            f"[{account}] excluding stale/dead pairs from target book: {detail}",
            level="warning", account=account,
            excluded=sorted(dq.excluded), reasons=dq.reasons)
        panel = {s: df for s, df in panel.items() if s not in dq.excluded}
    # Persist the verdict every bar, including the empty case — "checked, all
    # clear" is information, and a book silently trading a reduced universe must
    # be visible on the dashboard, not only in this process's stdout.
    state["data_quality"] = {"excluded": sorted(dq.excluded),
                             "reasons": dict(dq.reasons), "date": bar_date,
                             # Always present (usually empty): "checked, none" is
                             # information, and a book running on degraded bars
                             # must be visible, not inferable.
                             "close_only": sorted(dq.close_only),
                             "close_only_policy": policy}

    # --- market-hours gate (BEFORE compute_targets) -----------------------
    # A shut venue keeps serving its last close through _align's forward-fill, so
    # without this the book re-weights FX majors and equities at a dead price all
    # weekend, paying spread for exposure that cannot capture a move. Per SYMBOL,
    # not per run: a mixed book must keep trading crypto while its FX legs freeze.
    #
    # Frozen, never flattened. These names are dropped from the candidate universe
    # (so compute_targets never scores them — invariant #3: trims the set, never
    # re-weights) AND their existing weights are carried through untouched below,
    # because you cannot liquidate on a venue that is closed.
    #
    # `interval` is passed because a DAILY bar is stamped at midnight and names a
    # whole trading day. Judging a cash equity's intraday session against that
    # stamp would freeze the (daily) multiasset book's equities and bonds on every
    # ordinary weekday — the gate would quietly park the book forever.
    bar_ts = px.index[-1].to_pydatetime()
    shut = sessions.closed_symbols(symbols, bar_ts, interval)
    if shut:
        print(f"  [{account}] market hours: freezing "
              f"{sessions.session_report(symbols, bar_ts, interval)}")
        panel = {s: df for s, df in panel.items() if s not in shut}

    if state["last_bar_date"] == bar_date:
        # No new bar to trade, but keep the dashboard's "today's read" current by
        # refreshing the per-pair reasoning snapshot.
        if not state.get("risk_halted"):
            try:
                with acknowledge():
                    _, refresh_rationale = explain.decide_and_explain(panel, p, pool=pool)
                state["decisions"] = _stamp_bar_quality(refresh_rationale,
                                                        dq.close_only)
            except Exception as exc:                       # never let display break a run
                print(f"  [{account}] (decision refresh skipped: {exc!r})")
        save_state(account, state)      # today's read + the data-quality verdict
        print(f"  [{account}] no new bar ({bar_date}) — equity "
              f"{state['equity']:,.2f} {state['currency']}")
        return

    positions = {k: float(v) for k, v in state["positions"].items()}
    last_close = state.get("last_close", {})
    prev_equity = float(state["equity"] if state.get("equity") is not None
                        else state["initial_capital"])   # before today's mark

    # --- mark to market over the move since the last close ----------------
    pnl_frac = 0.0
    day_contribs: list[dict] = []          # per-pair P&L attribution for the daily summary
    # Unrounded per-instrument fractions, kept alongside the (rounded) display
    # contribs so the cumulative money accumulator stays exact.
    pnl_by_pair: dict[str, float] = {}
    for s, w in positions.items():
        lc = last_close.get(s)
        nc = px_last.get(s)
        if lc and nc and lc == lc and nc == nc and lc > 0:
            # Translate the position's quote-currency P&L into AUD: an AUD account
            # converts to the quote currency to hold the pair, so AUD/quote moves
            # (esp. AUD/USD) are part of the real P&L. Falls back to 1.0 when the
            # AUD/quote rate can't be derived (e.g. a crypto-only book).
            fxf = fxconv.conversion_factor(get_pair(s).quote, last_close, px_last)
            contrib = marks.position_contribution(w, lc, nc, fxf)
            pnl_frac += contrib
            pnl_by_pair[s] = pnl_by_pair.get(s, 0.0) + contrib
            day_contribs.append({"pair": s, "weight": round(w, 4),
                                 "move": round(nc / lc - 1.0, 6),     # the pair's own move
                                 "fx": round(fxf - 1.0, 6),           # AUD/quote translation
                                 "contrib": round(contrib, 6)})        # P&L as a frac of equity

    # Carry scales with the actual elapsed time since the last mark (so it's
    # correct for intraday/1-minute bars, not just daily). Daily is unchanged:
    # consecutive days -> 1.0, a weekend gap -> 3.0.
    elapsed = 1.0
    if state["last_bar_date"]:
        secs = (pd.Timestamp(bar_date) - pd.Timestamp(state["last_bar_date"])).total_seconds()
        elapsed = float(np.clip(secs / 86400.0, 0.0, 7.0))
    carry_frac = 0.0
    carry_by_pair: dict[str, float] = {}
    if p.include_carry:
        for s, w in positions.items():
            if w:
                c = abs(w) * get_pair(s).carry_fraction(px_last.get(s), _sign(w)) * elapsed
                carry_frac += c
                carry_by_pair[s] = carry_by_pair.get(s, 0.0) + c
        # Financing is NEGATIVE carry: margin interest on the long debit plus the
        # stock-loan fee on shorts. Equity/bond legs only — FX swap points above
        # already priced their own financing, so billing them here would charge
        # the same cost twice. Folding it into carry keeps the book identity
        # `equity - start == price_pnl + carry - cost` intact.
        fin_frac, fin_by_pair = marks.financing_fraction(
            positions, get_pair, margin_rate=cfg.MARGIN_RATE_ANNUAL,
            borrow_rate=cfg.SHORT_BORROW_ANNUAL, elapsed_days=elapsed)
        carry_frac -= fin_frac
        for s, c in fin_by_pair.items():
            carry_by_pair[s] = carry_by_pair.get(s, 0.0) - c

    equity = state["equity"] * (1.0 + pnl_frac + carry_frac)
    marked = equity              # equity after the mark, BEFORE today's spread

    # --- drawdown breaker --------------------------------------------------
    # Shared definition (trading_algo/risk_breaker): the peak does not rise
    # while halted and is re-based at resume, so a book still under its old
    # high after the cooldown is not instantly re-halted forever.
    was_halted = bool(state.get("risk_halted", False))
    peak, halted, cooldown = risk_breaker.breaker_step(
        equity=equity,
        peak=float(state.get("peak_equity", equity)),
        halted=was_halted,
        cooldown=int(state.get("halt_cooldown", 0) or 0),
        stop=p.max_drawdown_stop,
        cooldown_len=p.drawdown_cooldown_days)
    state["halt_cooldown"] = cooldown
    if halted and not was_halted:
        print(f"  [{account}] ⛔ drawdown {equity / peak - 1:.1%} breached "
              f"{p.max_drawdown_stop:.0%} — flattening for "
              f"{p.drawdown_cooldown_days} bars.")

    # --- target weights ----------------------------------------------------
    rationale: dict[str, dict] = {}
    if halted:
        target = pd.Series(dtype=float)
    else:
        with acknowledge():
            target, rationale = explain.decide_and_explain(panel, p, pool=pool)
        rationale = _stamp_bar_quality(rationale, dq.close_only)
    # Even the drawdown breaker cannot sell on a venue that is shut: `frozen`
    # outranks `force_flat`, so shut names are held until their session reopens
    # (the breaker stays on through the cooldown, so the next run flattens them).
    # Without that the book books an impossible flattening fill.
    ages = {k: int(v) for k, v in (state.get("bars_held") or {}).items()}
    new_positions = _apply_band(positions, target, p, frozen=shut,
                                bars_held=ages, force_flat=halted)
    # An order below the venue's minimum size cannot be placed (IBKR's IDEALPRO
    # needs 20,000 units), so the leg keeps its prior position rather than
    # booking a fill that no venue would accept. The BACKTEST applies the same
    # rule at the same point — if only one side did, paper and backtest would
    # hold different books from the same signal.
    for _s in list(new_positions):
        _d = new_positions.get(_s, 0.0) - positions.get(_s, 0.0)
        if _d and not marks.is_executable(_d, get_pair(_s), marked):
            new_positions[_s] = positions.get(_s, 0.0)
    state["bars_held"] = position_policy.advance_ages(
        positions, new_positions, ages, dust=_DUST)

    # --- turnover cost (cross half the spread on each weight change) -------
    cost_frac = 0.0
    cost_by_pair: dict[str, float] = {}
    trades = []
    for s in sorted(set(positions) | set(new_positions)):
        delta = new_positions.get(s, 0.0) - positions.get(s, 0.0)
        if abs(delta) < _DUST:
            continue
        price = px_last.get(s)
        # Spread + IBKR commission. The per-ORDER minimum is why commission is
        # charged per leg here rather than as a bps rate on total turnover: on a
        # small book the floor, not the rate, is the dominant term.
        c = marks.total_cost_fraction(delta, get_pair(s), price, marked)
        cost_frac += c
        cost_by_pair[s] = cost_by_pair.get(s, 0.0) + c
        why = rationale.get(s, {})
        # Execution-time AUD/quote factor, stamped at the trade bar's CLOSE (the
        # same px_last marks the book itself uses — an execution-time
        # approximation, not a tick-level fill rate). The dashboard blotter
        # prefers this stored value over reconstructing entry-time context from
        # today's panel; null when not derivable (e.g. no AUDUSD hub in px_last).
        apq = fxconv.aud_per_quote(get_pair(s).quote, px_last)
        trades.append({"date": bar_date, "pair": s,
                       "side": "BUY" if delta > 0 else "SELL",
                       "delta_weight": round(delta, 4),
                       "target_weight": round(new_positions.get(s, 0.0), 4),
                       "price": round(float(price), 5) if price == price else None,
                       "aud_per_quote": round(float(apq), 6) if apq else None,
                       # The equity the charge was computed against. Stamped for
                       # the same reason as aud_per_quote: commission has a
                       # per-ORDER floor and a per-SHARE rate, so it is NOT
                       # proportional to equity — the blotter cannot reconstruct
                       # it from a different equity base. Without this the book
                       # and the blotter disagree by the size of that day's cost.
                       "equity_at_trade": round(float(marked), 4),
                       "why": why.get("text"),
                       "regime": why.get("regime"),
                       "agents": why.get("agents"),
                       "indicators": why.get("indicators")})
    equity *= (1.0 - cost_frac)

    # --- cumulative money P&L (price / carry / spread, total and per leg) ---
    # The ONE place the book's fraction-of-equity marks become AUD amounts; the
    # dashboard reads it back rather than re-deriving (carry is unrecoverable
    # from the trades log). See _accrue_cumulative for the exact identity.
    _accrue_cumulative(state, bar_date, prev_equity, marked,
                       pnl_by_pair, carry_by_pair, cost_by_pair)

    # --- persist -----------------------------------------------------------
    state["equity"] = float(equity)
    state["positions"] = {k: round(v, 5) for k, v in new_positions.items()}
    # Drop the mark only for instruments excluded because their PRICE is
    # untrustworthy (stale / dead) — carrying that forward is what the gate
    # exists to stop. A close-only instrument is the opposite case: its price is
    # a good mark and only its bars are unusable, so it keeps marking whatever
    # residual weight the no-churn band leaves behind while it is out of scoring.
    price_bad = {s for s in dq.excluded
                 if dq.reasons.get(s) != bar_quality.CLOSE_ONLY_REASON}
    state["last_close"] = {s: float(px_last[s]) for s in symbols
                           if s in px_last.index and px_last[s] == px_last[s]
                           and s not in price_bad}
    state["last_bar_date"] = bar_date
    state["peak_equity"] = float(peak)
    state["risk_halted"] = halted
    state["decisions"] = rationale          # latest per-pair read (held or flat)
    # --- daily P&L attribution snapshot (the "what drove today" summary) ----
    day_contribs.sort(key=lambda c: -abs(c["contrib"]))
    state["daily"] = {
        "date": bar_date,
        "start_equity": round(prev_equity, 2),
        "end_equity": round(float(equity), 2),
        # rounded from the stored contribs so the breakdown sums exactly
        "pnl_pct": round(sum(c["contrib"] for c in day_contribs), 6) if day_contribs else round(pnl_frac, 6),
        "carry_pct": round(carry_frac, 6),      # financing/swap
        "cost_pct": round(-cost_frac, 6),       # spread paid on today's rebalance (negative)
        "net_pct": round(equity / prev_equity - 1.0, 6) if prev_equity else 0.0,
        "net_aud": round(float(equity) - prev_equity, 2),
        "by_pair": day_contribs,
        "halted": halted,
    }
    state["trades"].extend(trades)
    if not state["equity_history"] or state["equity_history"][-1][0] != bar_date:
        state["equity_history"].append([bar_date, round(float(equity), 2)])
    save_state(account, state)

    gross = sum(abs(v) for v in new_positions.values())
    ret = equity / state["initial_capital"] - 1.0
    print(f"  [{account}] {bar_date}  equity {equity:,.2f} {state['currency']} "
          f"({ret:+.2%})  gross {gross:.2f}x  {len(new_positions)} pairs  "
          f"{len(trades)} trades")


def run_all(synthetic: bool = False, pool: AgentPool | None = None,
            interval: str | None = None, source: str | None = None,
            exchange: str | None = None, use_ml: bool = False,
            use_champions: bool = False) -> None:
    accts = list_accounts() or list(cfg.ACCOUNTS)
    for name in accts:
        if account_exists(name):
            try:
                run_once(name, synthetic, pool=pool, interval=interval,
                         source=source, exchange=exchange, use_ml=use_ml,
                         use_champions=use_champions)
            except bar_quality.CloseOnlyBarsError as exc:
                # ONE book pointed at a source that can't produce signal-grade
                # bars must not trade — and must not stop the others' pass
                # either. Loud + skipped, never silent (a single-account
                # run_once still raises, so a human sees the traceback).
                print(f"  [{name}] ⛔ REFUSED — {exc}")
                notifications.notify(
                    "fx_bar_quality", f"[{name}] refused to trade: {exc}",
                    level="error", account=name)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def status(account: str) -> None:
    state = load_state(account)
    print("=" * 56)
    print(f"  FX Paper Account '{account}'  [{state['profile']}]  "
          f"(base {state['currency']}, source {state.get('source', 'yahoo')})")
    print("=" * 56)
    eq = pd.DataFrame(state["equity_history"], columns=["date", "equity"])
    if eq.empty:
        print("  No history yet — run a daily update first.")
    else:
        eq["date"] = pd.to_datetime(eq["date"])
        s = eq.set_index("date")["equity"]
        rets = s.pct_change(fill_method=None).dropna()
        print(f"  Inception        {s.index[0].date()}  "
              f"({state['initial_capital']:,.0f} {state['currency']})")
        print(f"  Current equity   {state['equity']:,.2f} {state['currency']}")
        print(f"  Total return     {state['equity'] / state['initial_capital'] - 1:+.2%}")
        if len(rets) > 20:
            # Calendar-time annualisation at the book's own bar cadence — the
            # ONE convention (see metrics.periods_per_year); daily books still
            # annualise at 252, hourly at 24*365.25.
            ppy = metrics.periods_per_year(s.index)
            vol = metrics.annualised_vol(rets, periods_per_year=ppy)
            print(f"  Ann. vol         {vol:.1%}")
            print(f"  Max drawdown     {metrics.max_drawdown(s).value:.2%}")
        print(f"  Trades to date   {len(state['trades'])}")
    if state.get("risk_halted"):
        print(f"  ⛔ RISK-HALTED   {state.get('halt_cooldown', 0)} bars remaining")
    print("\n  Open positions (signed weight = frac of equity):")
    if not state["positions"]:
        print("    (flat)")
    for s_, w in sorted(state["positions"].items(), key=lambda kv: -abs(kv[1])):
        side = "LONG " if w > 0 else "SHORT"
        print(f"    {side} {s_:<8} {w:+.3f}")


def compare(accounts: list[str]) -> None:
    print(f"{'Account':<12}{'Profile':<14}{'Capital':>12}{'Equity':>14}{'Return':>10}{'Trades':>8}")
    for name in accounts:
        if not account_exists(name):
            continue
        s = load_state(name)
        print(f"{name:<12}{s['profile']:<14}{s['initial_capital']:>12,.0f}"
              f"{s['equity']:>14,.2f}{s['equity'] / s['initial_capital'] - 1:>+9.2%}"
              f"{len(s['trades']):>8}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Multi-account FX paper trader")
    ap.add_argument("--account", default=None, help="account name (omit to run all)")
    ap.add_argument("--init", action="store_true", help="open the default accounts (matt + partner)")
    ap.add_argument("--capital", type=float, default=cfg.DEFAULT_CAPITAL)
    ap.add_argument("--profile", default="balanced", choices=cfg.profile_names())
    ap.add_argument("--force", action="store_true", help="overwrite existing state on --init")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--compare", nargs="+", metavar="ACCT")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--synthetic", action="store_true", help="run offline on synthetic data")
    ap.add_argument("--bar", default=None,
                    help="data bar interval, e.g. 60m / 15m / 1m (default: each "
                         "book's own cadence, else daily). Live intraday needs a "
                         "real-time feed; see docs/HFT_REALITY.md.")
    ap.add_argument("--source", default=None, choices=feeds.SOURCES,
                    help="market-data source: yahoo (default), auto (per-symbol "
                         "routing: real crypto via ccxt, FX bars via yahoo), "
                         "crypto, oanda, alpaca, openbb, frankfurter (ECB daily "
                         "fixings — CLOSE-ONLY, see --close-only-signals). "
                         "See docs/DATA_FEEDS.md.")
    ap.add_argument("--close-only-signals", default=None,
                    dest="close_only_signals", choices=list(bar_quality.POLICIES),
                    help="on --init: what this book does when a source gives bars "
                         "with no intrabar range (frankfurter/ECB). refuse "
                         "(default) / exclude those instruments / allow the "
                         "degraded ADX-ATR-Donchian reading. See docs/DATA_FEEDS.md.")
    ap.add_argument("--exchange", default=None,
                    help="crypto exchange via ccxt (e.g. binance) for the crypto "
                         "source; default binance. See docs/CRYPTO_HF.md.")
    ap.add_argument("--universe", default=None,
                    help="on --init with --account, open the book over this set: a "
                         f"named preset ({', '.join(pairs.UNIVERSES)}) or a comma-"
                         "separated symbol list. The book is locked to it.")
    args = ap.parse_args(argv)
    guard_synthetic_state_dir(getattr(args, "synthetic", False))

    if args.list:
        print("Accounts:", ", ".join(list_accounts()) or "(none)")
    elif args.compare:
        compare(args.compare)
    elif args.init:
        if args.account:
            # A non-yahoo source (or the hf_crypto profile) seeds that source's
            # natural universe — crypto for ccxt, FX majors for OANDA, US equities
            # for Alpaca/OpenBB — and the book remembers its source.
            src = feeds.resolve_source(args.source, args.exchange)
            if args.profile == "hf_crypto" and src == "yahoo":
                src = "crypto"
            # An explicit --universe wins over the source's natural set and locks
            # the book to it (init_account locks whenever symbols is not None).
            symbols: list[str] | None
            if args.universe:
                symbols = pairs.resolve_universe(args.universe)
            else:
                # `auto` shares yahoo's mixed FX+crypto universe and, like yahoo,
                # stays UNLOCKED so new default instruments are picked up.
                symbols = (None if src in ("yahoo", feeds.AUTO)
                           else feeds.default_universe(src, args.profile))
            init_account(args.account, args.capital, args.profile, symbols=symbols,
                         source=src, bar=args.bar or "1d", force=args.force,
                         close_only_signals=args.close_only_signals)
        else:
            init_defaults(args.synthetic, force=args.force)
    elif args.status:
        if not args.account:
            raise SystemExit("--status needs --account")
        status(args.account)
    elif args.account:
        run_once(args.account, args.synthetic, interval=args.bar,
                 source=args.source, exchange=args.exchange)
    else:
        run_all(args.synthetic, interval=args.bar,
                source=args.source, exchange=args.exchange)


if __name__ == "__main__":
    main()
