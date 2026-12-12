"""Build the dashboard's JSON state snapshot from the persisted paper account.

Reads paper_state_{account}.json, marks every position to the latest available
price, converts each sleeve to the base currency, computes the regime per sleeve,
and assembles the contract the frontend consumes. Pure read — never mutates state.
"""
from __future__ import annotations

import math
import os
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from .. import config as cfg
from .. import (attribution, crowding, fx, local_perf, metrics, paper_trade,
                pnl, promotion, signals, tca)
from ..regions import get_region
from . import meta

HISTORY_BARS = 66          # ~90 calendar days of closes for the hover popovers


def _num(v, nd: int | None = None):
    """A mark the book could not be valued on is None, never a number.

    json.dumps emits a BARE `NaN` token for a float nan — which is not JSON, so
    `await r.json()` throws, loadJSON returns null and the whole account page
    renders empty with no error shown. `state/paper_state_full.json` carries
    exactly this today (four unvaluable marks in equity_history). The frontend
    already guards with Number.isFinite on the assumption that NaN "reaches the
    browser as null"; this is what makes that assumption true.
    """
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return round(v, nd) if nd is not None else v


def _nan_free(obj):
    """Same guarantee as `_num`, applied through a nested analytics block."""
    if isinstance(obj, float):
        return _num(obj)
    if isinstance(obj, dict):
        return {k: _nan_free(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_nan_free(v) for v in obj]
    return obj


def _try(fn, *args):
    """Run one observability analytic, returning None if it can't be computed.

    These blocks are diagnostics ABOUT the book, not the book itself: a thin or
    oddly-shaped account (no trades, a single sleeve, a short history) must never
    take the whole snapshot down with a 500. Null means "not computable" and the
    UI says so — we never substitute a plausible-looking zero."""
    try:
        return fn(*args)
    except Exception:
        return None


def _benchmark_curve(index_by_region: dict, eq_hist: list, initial: float,
                     synthetic: bool) -> list[dict]:
    """Equal-weight buy-and-hold of the regional indices (in AUD), normalised to
    `initial` at the account's inception, sampled at the equity-history dates.
    Returns [] on any failure (frontend treats it as optional)."""
    if not eq_hist or not index_by_region:
        return []
    try:
        dates = pd.to_datetime([d for d, _ in eq_hist])
        currencies = sorted({ccy for _, ccy in index_by_region.values()})
        # Cached FX: this is a benchmark line on a daily-bar chart, not a mark —
        # it does not justify an uncached Yahoo fetch on every /api/state hit.
        fx_tbl = (fx.synthetic_fx(currencies, base=cfg.BASE_CURRENCY) if synthetic
                  else fx.load_fx(currencies, cfg.START, base=cfg.BASE_CURRENCY))
        parts = []
        for idx, ccy in index_by_region.values():
            mult = fx.align_fx(fx_tbl, idx.index, ccy)
            idx_aud = (idx * mult).reindex(dates, method="ffill").bfill()
            parts.append(idx_aud / idx_aud.iloc[0])
        norm = sum(parts) / len(parts)
        return [{"date": d.strftime("%Y-%m-%d"), "value": round(float(initial * v), 2)}
                for d, v in zip(dates, norm)]
    except Exception:
        return []


def _net_parts(realized: float, unrealized: float, income: float,
               net: float) -> dict[str, float]:
    """NET P&L and the parts it splits into, in base currency.

    Each part is rounded to the cent FIRST and OTHER is taken from the rounded
    parts, so the parts shown sum exactly to the NET shown. OTHER is what NET
    holds that the named parts do not: entry costs still in open lots, and the
    FX move on the funded capital."""
    r, u, i, n = (round(v, 2) for v in (realized, unrealized, income, net))
    return {"realized_base": r, "unrealized_base": u, "income_base": i,
            "other_base": round(n - r - u - i, 2), "net_pnl_base": n}


def closed_trades(trades: list[dict], snap_fx: dict,
                  base: str = cfg.BASE_CURRENCY) -> dict:
    """FIFO round-trips derived from the fills ledger — the single source of
    truth (see `trading_algo.pnl`). Fills already include modelled slippage, so
    `net` is price P&L less both entry and exit commissions/stamp. This is the
    same reconstruction paper_trade stamps onto each sell, presented for the UI
    with FX conversion, holding period and partial-lot notes. A round trip in
    a currency with no rate has no base amount (`net_base` None) and is out
    of the total, never converted at parity (`fx.base_per_local`)."""
    _, realized = pnl.build_lots(trades)
    rows: list[dict] = []
    for r in realized:
        mult = fx.base_per_local(snap_fx, r["currency"], base)
        try:
            held = (date.fromisoformat(r["date"]) - date.fromisoformat(r["entry_date"])).days
        except (ValueError, TypeError):
            held = 0
        costs = r["entry_cost"] + r["exit_cost"]
        net = r["net"]
        # Which way round the trip was. pnl._close knows this exactly (`lot_dir`)
        # and then discards it, so recover it from the identity it used:
        # gross = lot_dir × (exit notional − entry notional). Without it a
        # profitable SHORT cover reads "120.00 → 100.00 · +$198 · +16.5%" in
        # green — a gain on a price that fell — and looks like a data error.
        # None when the price did not move at all (nothing to infer from).
        move = r["filled"] * r["exit"] - r["entry_notional"]
        side = None if abs(move) < 1e-9 else (
            "LONG" if (r["gross"] > 0) == (move > 0) else "SHORT")
        rows.append({
            "date": r["date"], "ticker": r["ticker"], "region": r["region"],
            "currency": r["currency"], "qty": r["filled"], "side": side,
            "entry": round(r["entry"], 4), "exit": round(r["exit"], 4),
            "held_days": held,
            "gross": round(r["gross"], 2), "costs": round(costs, 2),
            "net": round(net, 2),
            "net_base": round(net * mult, 2) if mult else None,
            "return_pct": round(net / r["entry_notional"], 4) if r["entry_notional"] else 0.0,
            "note": f"PARTIAL {r['filled']}/{r['filled'] + r['left_over']}" if r["left_over"] else "",
        })
    rows.sort(key=lambda r: (r["date"], -abs(r["net_base"] or 0.0)))
    by_ccy: dict[str, float] = {}
    for r in rows:
        by_ccy[r["currency"]] = by_ccy.get(r["currency"], 0.0) + r["net"]
    return {
        "rows": rows,
        "net_base": round(sum(r["net_base"] for r in rows
                              if r["net_base"] is not None), 2),
        "wins": sum(1 for r in rows if r["net"] > 0),
        "count": len(rows),
        "by_currency": [{"currency": c, "net": round(v, 2)} for c, v in by_ccy.items()],
    }


def _next_rebalance(as_of: str, last_rebalance_months: list[str | None]) -> str:
    """Next execution date. Normally the first weekday of the month after
    `as_of` (signals decided at month-end, trades execute T+1) — but if any
    sleeve hasn't rebalanced in the as_of month yet, the very next engine run
    will trade, so report the next weekday instead."""
    try:
        d = date.fromisoformat(as_of)
    except ValueError:
        d = date.today()
    if any(m is not None and m < as_of[:7] for m in last_rebalance_months):
        nxt = d + timedelta(days=1)
    else:
        nxt = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt.isoformat()


def _month_return(sleeve_hist: list[dict], key: str) -> float | None:
    """This-month % move of one sleeve, from the persisted sleeve history.
    Baseline is the last mark BEFORE the month (so rebalance-day moves count);
    falls back to the first in-month mark for a book born this month.

    None means NOT MEASURABLE and the screens say so. It used to return 0.0
    there — which reads as "flat", a measurement nobody made — and `h.get(key)`
    admitted NaN (truthy) while rejecting a legitimately-zero mark (falsy), so
    an unvaluable sleeve poisoned the payload with a bare NaN token.
    """
    vals = [(h["date"], _num(h.get(key))) for h in sleeve_hist]
    vals = [(d, v) for d, v in vals if v is not None]
    if not vals:
        return None
    month = vals[-1][0][:7]
    prior = [v for d, v in vals if d[:7] < month]
    in_month = [v for d, v in vals if d[:7] == month]
    base = prior[-1] if prior else (in_month[0] if len(in_month) > 1 else None)
    if not base or base <= 0 or not in_month:
        return None
    return round(in_month[-1] / base - 1.0, 4)


def _safe_price(px, ticker: str) -> float:
    v = px.get(ticker)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return v if v == v else 0.0  # NaN -> 0


def build_snapshot(account: str, synthetic: bool = False) -> dict:
    """Assemble the full dashboard state for one account."""
    if not os.path.exists(paper_trade._state_file(account)):
        raise FileNotFoundError(f"no account '{account}'")

    state = paper_trade.load_state(account)
    # Iterate the account's OWN regions (a small account may trade only one),
    # and size the FX snapshot off THAT set — an account on a registered-but-
    # unfunded region (e.g. TSX/CAD) trades a currency ALLOCATIONS never lists.
    regions = list(state.get("allocations") or cfg.ALLOCATIONS)
    # Carry forward the last known-good rates (prev): a single failed pair must
    # never surface as a NaN rate, NaN sleeve equity or NaN headline AUM.
    snap_fx = paper_trade.fx_snapshot(synthetic, prev=state.get("fx_snapshot"),
                                      regions=regions)

    # Realised P&L and open-position cost basis are both derived from the fills
    # ledger (the single source of truth), so the OVERVIEW tiles and the
    # closed-trades ledger are computed the same way and can never disagree.
    base = state.get("base_currency", cfg.BASE_CURRENCY)
    closed = closed_trades(state["trades"], snap_fx, base)
    unvalued: list[str] = []      # sleeves with no rate: out of every NET part
    open_lots, _ = pnl.build_lots(state["trades"])
    basis = pnl.open_basis(open_lots)

    sleeves_out, as_of = [], ""
    total_base = total_cash_base = total_unrealized_base = 0.0
    total_invested_base = total_gross_base = 0.0
    total_realized_base = closed["net_base"]   # FIFO round-trips, net of costs
    index_by_region: dict[str, tuple] = {}
    n_positions = 0
    history: dict[str, dict] = {}
    index_state: list[dict] = []

    for k in regions:
        region = get_region(k)
        prices, index_px = paper_trade.latest_region_data(region, synthetic)
        px = prices.iloc[-1]
        px_prev = prices.iloc[-2] if len(prices) > 1 else px  # for day-change
        as_of = max(as_of, prices.index[-1].strftime("%Y-%m-%d"))
        sleeve = state["sleeves"][k]
        # Guard the per-currency rate: a failed pair with no prior to carry is
        # OMITTED from the snapshot, so treat a missing/non-finite rate as
        # unvaluable (0) rather than let a NaN poison this sleeve's base equity
        # and the headline AUM. The sleeve still shows its local holdings.
        m = fx.base_per_local(snap_fx, region.currency, base) or 0.0
        if not m:
            unvalued.append(k)
        regime = ("RISK_ON"
                  if bool(signals.index_risk_on(index_px, region.params).iloc[-1])
                  else "RISK_OFF")
        index_state.append({"region": k, "symbol": region.index_ticker,
                            "risk_on": regime == "RISK_ON"})

        invested_local = 0.0
        gross_local = 0.0        # Σ|position value| — true gross for a levered/short book
        positions = []
        for t, sh in sleeve["positions"].items():
            if t in prices.columns:
                tail = prices[t].dropna().tail(HISTORY_BARS)
                history[t] = {
                    "dates": [d.strftime("%Y-%m-%d") for d in tail.index],
                    "closes": [round(float(v), 4) for v in tail],
                }
            mark = _safe_price(px, t)
            prev_price = _safe_price(px_prev, t)
            avg = float(basis.get((k, t)) or mark)   # actual cost from the fills ledger
            # A held name with NO price on the latest bar is UNPRICED, not
            # worthless. data.load_region does not forward-fill and delisting.py
            # deliberately terminates a dead series, so a halt/delisting leaves
            # a NaN tail — and _safe_price's 0.0 then printed "−100.00%" on the
            # row and quietly subtracted the whole cost basis from TOTAL EQUITY.
            # Hold it at cost, mark nothing, and SAY it is unpriced.
            priced = mark > 0.0
            price = mark if priced else avg
            val_local = sh * price
            invested_local += val_local
            gross_local += abs(val_local)
            day_change = (price / prev_price - 1.0) if (priced and prev_price) else 0.0
            # The POSITION's return, not the instrument's: on a short a falling
            # price is a gain. Without the flip these columns contradicted the
            # money column beside them — a short marked +44% green next to
            # −A$202 red — because `price/avg - 1` describes the stock, not the
            # book. DAY is the same claim over one bar and needs the same flip:
            # a short whose stock rose 2% did NOT make 2% today.
            unrl_pct = (price / avg - 1.0) if avg else 0.0
            if sh < 0:
                unrl_pct = -unrl_pct
                day_change = -day_change
            unrl_base = sh * (price - avg) * m
            total_unrealized_base += unrl_base
            positions.append({
                "ticker": t, "shares": int(sh),
                "price": round(price, 4),
                "priced": priced,
                "value_local": round(val_local, 2),
                "value_base": round(val_local * m, 2),
                "day_change": round(day_change, 4),
                "change_local": round(price - prev_price, 4) if priced else 0.0,
                "avg_cost": round(avg, 4),
                "unrealized_pct": round(unrl_pct, 4),
                "unrealized_base": round(unrl_base, 2),
            })
        cash_local = float(sleeve["cash"])
        eq_local = cash_local + invested_local
        eq_base = eq_local * m

        total_base += eq_base
        total_cash_base += cash_local * m
        total_invested_base += invested_local * m
        total_gross_base += gross_local * m
        index_by_region[k] = (index_px, region.currency)
        n_positions += len(positions)
        sleeves_out.append({
            "key": k, "name": region.name, "currency": region.currency,
            "regime": regime,
            "index_ticker": region.index_ticker,
            "fx_rate": round(float(m), 4),
            "month_return": _month_return(state.get("sleeve_history", []), k),
            "cash_local": round(cash_local, 2),
            "invested_local": round(invested_local, 2),
            "equity_local": round(eq_local, 2),
            "equity_base": round(eq_base, 2),
            "cash_pct": round(cash_local / eq_local, 4) if eq_local else 1.0,
            "last_rebalance_month": sleeve.get("last_rebalance_month"),
            # Momentum-crash early warning for this sleeve's CANDIDATE book (its
            # top-N by momentum), off the prices already loaded above. Read
            # against THIS book's params — a 6-name profiled book must not be
            # scored on the 10-name default set. Observability only, never sizing.
            "crowding": _try(crowding.crowding_report, prices, index_px,
                             replace(region, params=paper_trade._account_params(state, region))),
            "_positions": positions,
        })

    # Judge each sleeve in its OWN currency: the strategy's return apart from
    # the FX move the AUD line folds in (local_perf). Null = no local history.
    local_rep = _nan_free(_try(local_perf.report, state, account)) or {}
    local_by_key = local_rep.get("sleeves") or {}

    # weights of the total book (fill now that total_base is known)
    denom = total_base or 1.0
    for s in sleeves_out:
        lp = local_by_key.get(s["key"])
        s["local_perf"] = ({kk: lp[kk] for kk in ("from", "to", "local_return",
                                                    "aud_return", "fx_effect")}
                           if lp else None)
        s["weight"] = round(s["equity_base"] / denom, 4)
        for p in s["_positions"]:
            p["weight"] = round(p["value_base"] / denom, 4)
        s["positions"] = s.pop("_positions")

    # fees grouped by currency, and totalled into the base currency
    fees: dict[str, float] = {}
    stamp: dict[str, float] = {}
    for t in state["trades"]:
        fees[t["currency"]] = fees.get(t["currency"], 0.0) \
            + t.get("commission", 0.0) + t.get("stamp_duty", 0.0)
        if t.get("stamp_duty"):
            stamp[t["currency"]] = stamp.get(t["currency"], 0.0) + t["stamp_duty"]
    fees_base = sum(v * (fx.base_per_local(snap_fx, c, base) or 0.0) for c, v in fees.items())

    eq_hist = state.get("equity_history", [])
    # The last mark the book could actually be VALUED on. Taking eq_hist[-1]
    # blind picked up a NaN and turned day_change into a NaN token; falling
    # back to initial capital would report the whole book's return as "today".
    prev_equity = next((v for _, v in reversed(eq_hist) if _num(v) is not None),
                       state["initial_capital_base"])
    initial = state["initial_capital_base"]
    benchmark_curve = _benchmark_curve(index_by_region, eq_hist, initial, synthetic)

    # Fills only: the SPA builds its blotter, trade feed, LAST FILL and fill
    # counts off this list. A cash event (a dividend) is income, not a trade,
    # and reaches the screen as INCOME, one part of NET P&L below.
    fills = [t for t in state["trades"] if pnl.is_fill(t)]
    blotter = [{**t, "value": round(t["shares"] * t["fill"], 2)} for t in fills]
    income_base = sum(pnl.cash_amount(t) * (fx.base_per_local(snap_fx, t["currency"], base) or 0.0)
                      for t in state["trades"] if pnl.is_cash_event(t))
    # A sleeve with no rate is valued at 0, so its share of the starting
    # capital comes off too: NET covers the sleeves it can value, and says
    # which it left out (`unvalued`).
    allocs = state.get("allocations") or cfg.ALLOCATIONS
    net_base = total_base - initial * (1.0 - sum(allocs.get(k, 0.0) for k in unvalued))
    other_note = ("entry costs still in open positions, and the FX move on the "
                  "funded capital" + ("; plus the FX spread paid on allocation "
                                      "true-ups" if cfg.PAPER_ALLOCATION_REBALANCE
                                      else ""))

    # A running peak INCLUDES the current mark. paper_trade only updates it on a
    # scheduled run, while this endpoint re-marks live, so today's equity could
    # sit above the persisted high-water mark — and off_peak then came out
    # POSITIVE ("OFF-PEAK +89.96%"), which cannot happen to a real book. And it
    # is the ALL-TIME high: the breaker's stored mark re-bases on a resume.
    peak = max(metrics.all_time_peak(eq_hist, initial,
                                     state.get("peak_equity_base"), total_base),
               1e-9)

    # The knobs THIS book actually runs: its profile's param_overrides layered on
    # the shared defaults through the SAME StrategyParams path paper_trade sizes
    # with (`_account_params`) — no second, hand-merged copy of the rule. Without
    # this the METHOD tab describes an unprofiled book, so a 3× leveraged or
    # market-neutral account read as plain long-only momentum.
    overrides = state.get("param_overrides") or {}
    params = cfg.DEFAULT_PARAMS.with_overrides(**overrides) if overrides else cfg.DEFAULT_PARAMS
    knobs = meta.BOOK_KNOBS
    # Union with the book's own overrides so a future profile knob can never be
    # silently omitted from the screen that claims to describe the book.
    params_out = {k: getattr(params, k) for k in dict.fromkeys(knobs + tuple(overrides))}

    return {
        "kind": "equity",
        # single-sleeve SMALL screens; multi-region books keep the full UI
        "micro": bool(initial) and initial < paper_trade.MICRO_THRESHOLD
                 and len(regions) == 1,
        "peak_equity": round(peak, 2),
        "off_peak": round(total_base / peak - 1.0, 6) if peak else 0.0,
        "risk_halted": bool(state.get("risk_halted", False)),
        # How much of the sit-out is left. A halted book that cannot say when it
        # resumes is only half the story, and the screens must not invent a
        # number: absent stays absent rather than becoming 0.
        "halt_cooldown": state.get("halt_cooldown"),
        # THIS book's breaker, resolved exactly as paper_trade enforces it — key
        # absent means "use the global", key present with None means DISABLED (the
        # `ultra` profile). Emitting the global unconditionally made a 3× book
        # with no circuit breaker read "BREAKER ARMED @ -25%" on screen.
        "breaker": paper_trade._account_drawdown_stop(state),
        "min_viable": cfg.MIN_VIABLE_EQUITY_BASE,
        "next_rebalance": _next_rebalance(
            as_of, [s.get("last_rebalance_month") for s in sleeves_out]),
        "index_state": index_state,
        "history": history,
        "blotter": blotter,
        "closed": closed,
        "stamp_duty": [{"currency": c, "amount": round(v, 2)} for c, v in stamp.items()],
        "account": account,
        "base_currency": state.get("base_currency", cfg.BASE_CURRENCY),
        "as_of": as_of,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "synthetic": synthetic,
        "kpis": {
            "total_equity": round(total_base, 2),
            "initial_capital": initial,
            "total_return": (round(attribution.since_inception(state, total_base), 4)
                             if initial else 0.0),
            "day_change": round(total_base / prev_equity - 1, 4) if prev_equity else 0.0,
            "day_change_base": round(total_base - prev_equity, 2),
            "target_vol": params.target_vol,      # this book's, not the global
            "n_trades": len(fills),
            "n_positions": n_positions,
            "cash_pct": round(total_cash_base / denom, 4),
            # --- total financial position (all in base currency) ---
            "invested_base": round(total_invested_base, 2),
            "cash_base": round(total_cash_base, 2),
            "fees_base": round(fees_base, 2),
            **_net_parts(total_realized_base, total_unrealized_base,
                         income_base, net_base),
            "other_note": other_note,
            "unvalued": sorted({get_region(k).currency for k in unvalued}),
            # Gross = Σ|position value| / equity — the real leverage of the book
            # (a 3× book reads ~3.0; a 100/100 long-short book ~2.0). Net long
            # exposure is invested_base/equity, reported separately below.
            "gross_exposure": round(total_gross_base / denom, 4),
            "net_exposure": round(total_invested_base / denom, 4),
            "fees": [{"currency": c, "amount": round(v, 2)} for c, v in fees.items()],
        },
        "allocations": state.get("allocations", cfg.ALLOCATIONS),
        "params": params_out,
        # Realized-vs-modelled slippage per region, off the persisted fills.
        "tca": _try(tca.tca_report, state["trades"]),
        # Realized return and cost drag per region. No predicted curve is passed
        # (this endpoint must not refetch a backtest — invariant #1), so the
        # report simply carries no divergence / tracking-error keys and the
        # screen says why; nothing here is filled in with a stand-in.
        "attribution": _nan_free(_try(attribution.attribution_report, state)),
        # Book-level AUD return vs constant-currency (every FX rate held still).
        "local_perf": local_rep.get("book"),
        # promotion.equity comes off the last persisted mark, and `nan >= MIN`
        # is False — so an unvaluable mark failed the capacity gate as though
        # the book were undercapitalised, and put another NaN in the payload.
        "promotion": _nan_free(_try(promotion.promotion_check, state)),
        "benchmark_curve": benchmark_curve,
        "fx": snap_fx,
        # Both curves go out NaN-free (see _num): one unvaluable mark used to
        # make the entire payload invalid JSON and blank the account page.
        "equity_curve": [{"date": d, "equity": _num(e)} for d, e in eq_hist],
        "sleeve_curves": [{kk: (vv if kk == "date" else _num(vv))
                           for kk, vv in row.items()}
                          for row in (state.get("sleeve_history") or [])],
        "sleeves": sleeves_out,
    }
