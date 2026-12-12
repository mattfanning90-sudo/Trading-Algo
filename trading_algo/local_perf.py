"""Judge each sleeve in its OWN currency — split AUD return into strategy vs FX.

Every equity sleeve trades in its local currency (invariant #6) but the book
reports in AUD. A sleeve's AUD value therefore moves for two unrelated reasons:
the strategy's positions, and the AUD exchange rate. Over a short window the
second can swamp the first — on 2026-12-08 the `full` book's US sleeve sold its
whole book for a ~163 USD trading loss, yet its AUD value had RISEN ~3% since
inception, entirely on USD/AUD. Reading the AUD line alone credits the strategy
with a currency move it never chose.

This module answers "did the STRATEGY make money?" by keeping the two apart:

  local return     chain-linked return of the sleeve's equity in its own
                   currency — the number that measures the strategy;
  AUD return       the same sleeve translated at each mark's rate;
  FX effect        (1 + AUD) / (1 + local) − 1 — the currency move alone;
  constant-ccy     book-level: each period's sleeve LOCAL returns weighted by
                   the sleeves' AUD shares at the start of the period — the
                   book's return with every currency held still.

Data. `sleeve_history` keeps only AUD values and the book keeps only its LATEST
`fx_snapshot`, so the split was not derivable (see attribution's
`fx_translation` line). From now on each paper run appends a row to
`sleeve_local_history`:

    {"date": "2026-12-11",
     "values": {"US": 16833.03, ...},     # sleeve equity, LOCAL currency
     "fx":     {"US": 1.5323, ...},       # base (AUD) per 1 local, as valued
     "flows":  {"US": -812.4, ...}}       # optional: allocation true-up cash
                                          # moved AFTER this mark (local ccy)

Rows written before that existed are reconstructed from git history by
`scripts/backfill_local_history.py` into `state/local_history_{account}.json`
(a file no scheduler writes, so it can never conflict with the bots' state
commits); `local_rows()` merges the two, the live state winning on a date
clash.

The window starts at the first recorded MARK, not at inception cash: the open
day's mark already contains a day of FX and price movement. Reporting only —
nothing here feeds a trading decision.

    python -m trading_algo.local_perf --account full
    python -m trading_algo.local_perf --all
"""
from __future__ import annotations

import argparse
import json
import math
import os

from . import config as cfg

KEY = "sleeve_local_history"
def state_dir() -> str:
    """paper_trade.STATE_DIR, read at call time so an override (env var, or a
    test's monkeypatch) is honoured. Lazy import: paper_trade imports us."""
    from . import paper_trade
    return paper_trade.STATE_DIR


def backfill_path(account: str, directory: str | None = None) -> str:
    return os.path.join(directory or state_dir(), f"local_history_{account}.json")


def make_row(date: str, breakdown: dict, rates: dict,
             flows: dict | None = None) -> dict:
    """One history row from paper_trade's valuation.

    `breakdown` is paper_trade's ``{sleeve: (equity_local, ccy, equity_base)}``;
    `rates` maps sleeve -> base-per-local rate it was valued at. Non-zero
    `flows` (local currency, + = cash in) are kept; zero ones are dropped."""
    row: dict = {"date": date,
                 "values": {k: round(float(v[0]), 2) for k, v in breakdown.items()},
                 "fx": {k: float(rates[k]) for k in breakdown}}
    fl = {k: round(float(v), 2) for k, v in (flows or {}).items() if abs(v) >= 0.005}
    if fl:
        row["flows"] = fl
    return row


def _finite_pos(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def local_rows(state: dict, account: str | None = None,
               directory: str | None = None) -> list[dict]:
    """Backfill rows (if any) merged with the live state's rows, date-sorted.
    The live state wins where both have the same date."""
    by_date: dict[str, dict] = {}
    acct = account or state.get("account")
    if acct:
        path = backfill_path(acct, directory)
        if os.path.exists(path):
            with open(path) as f:
                for r in json.load(f).get("rows", []):
                    by_date[r["date"]] = r
    for r in state.get(KEY) or []:
        by_date[r["date"]] = r
    return [by_date[d] for d in sorted(by_date)]


def sleeve_split(rows: list[dict], key: str) -> dict | None:
    """Chain-linked local / AUD / FX returns for one sleeve over `rows`.

    Period i runs from mark i-1 (plus any cash moved in right after it) to mark
    i, so an allocation transfer is never counted as return. A row missing the
    sleeve (or holding a non-finite value) breaks the chain: the next valid row
    re-anchors rather than spanning the gap with an unknown flow."""
    loc = aud = 1.0
    prev = None              # (value_local_after_flow, fx)
    first = last = None
    periods = 0
    for r in rows:
        v, x = r.get("values", {}).get(key), r.get("fx", {}).get(key)
        if not (_finite_pos(v) and _finite_pos(x)):
            prev = None
            continue
        if prev is not None:
            pv, px = prev
            if pv > 0:
                loc *= v / pv
                aud *= (v * x) / (pv * px)
                periods += 1
        first = first or r["date"]
        last = r["date"]
        after = v + float((r.get("flows") or {}).get(key, 0.0))
        prev = (after, x)
    if first is None:
        return None
    local_ret, aud_ret = loc - 1.0, aud - 1.0
    return {"from": first, "to": last, "periods": periods,
            "local_return": local_ret, "aud_return": aud_ret,
            "fx_effect": (1.0 + aud_ret) / (1.0 + local_ret) - 1.0}


def book_split(rows: list[dict]) -> dict | None:
    """Book-level AUD return vs constant-currency return over `rows`.

    Constant-currency period return = Σ w_k · r_local_k with w_k the sleeve's
    AUD share at the START of the period (after flows). AUD period return =
    Σ w_k · r_aud_k on the same weights, so the two differ only by FX."""
    cc = aud = 1.0
    periods = 0
    prev: dict | None = None
    first = last = None
    for r in rows:
        vals, fxs = r.get("values", {}), r.get("fx", {})
        ok = {k for k in vals if _finite_pos(vals[k]) and _finite_pos(fxs.get(k))}
        if prev and ok and set(prev) <= ok:
            tot = sum(pv * px for pv, px in prev.values())
            if tot > 0:
                rc = ra = 0.0
                for k, (pv, px) in prev.items():
                    w = pv * px / tot
                    rc += w * (vals[k] / pv - 1.0)
                    ra += w * (vals[k] * fxs[k] / (pv * px) - 1.0)
                cc *= 1.0 + rc
                aud *= 1.0 + ra
                periods += 1
        if ok:
            first = first or r["date"]
            last = r["date"]
            fl = r.get("flows") or {}
            prev = {k: (vals[k] + float(fl.get(k, 0.0)), fxs[k]) for k in ok}
        else:
            prev = None
    if first is None:
        return None
    return {"from": first, "to": last, "periods": periods,
            "aud_return": aud - 1.0, "constant_ccy_return": cc - 1.0,
            "fx_effect": aud / cc - 1.0 if cc > 0 else float("nan")}


def report(state: dict, account: str | None = None,
           directory: str | None = None) -> dict:
    """Everything above for one equity book."""
    rows = local_rows(state, account, directory)
    ccy = {k: sl.get("currency") for k, sl in (state.get("sleeves") or {}).items()}
    sleeves = {}
    for k in ccy:
        s = sleeve_split(rows, k)
        if s is not None:
            sleeves[k] = {"currency": ccy[k], **s}
    return {"account": account or state.get("account"),
            "base_currency": state.get("base_currency", cfg.BASE_CURRENCY),
            "rows": len(rows), "book": book_split(rows), "sleeves": sleeves}


def format_report(rep: dict) -> str:
    out = [f"=== {rep['account']} — judged in local currency "
           f"({rep['rows']} marks) ==="]
    if not rep["rows"]:
        out.append("  no local-currency history yet (run "
                   "scripts/backfill_local_history.py, or wait for the next "
                   "paper run)")
        return "\n".join(out)
    base = rep["base_currency"]
    out.append(f"  {'sleeve':<6}{'ccy':<5}{'window':<25}{'LOCAL':>9}"
               f"{base:>9}{'FX':>9}")
    for k, s in rep["sleeves"].items():
        out.append(f"  {k:<6}{s['currency']:<5}{s['from'] + ' → ' + s['to']:<25}"
                   f"{s['local_return']:>+9.2%}{s['aud_return']:>+9.2%}"
                   f"{s['fx_effect']:>+9.2%}")
    b = rep["book"]
    if b:
        out.append(f"  {'BOOK':<6}{'—':<5}{b['from'] + ' → ' + b['to']:<25}"
                   f"{b['constant_ccy_return']:>+9.2%}{b['aud_return']:>+9.2%}"
                   f"{b['fx_effect']:>+9.2%}   (LOCAL = constant-currency)")
    out.append("  LOCAL is the strategy's result; FX is the currency move it "
               "did not choose. Window starts at the first mark, not inception.")
    return "\n".join(out)


def _equity_accounts(directory: str | None = None) -> list[str]:
    directory = directory or state_dir()
    return sorted(f[len("paper_state_"):-len(".json")] for f in os.listdir(directory)
                  if f.startswith("paper_state_") and f.endswith(".json"))


def _load(account: str) -> dict:
    # Lazy: paper_trade imports this module to write rows.
    from . import paper_trade
    return paper_trade.load_state(account)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--account")
    g.add_argument("--all", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    accts = _equity_accounts() if a.all else [a.account]
    reps = [report(_load(acct), acct) for acct in accts]
    if a.json:
        print(json.dumps(reps, indent=1))
    else:
        print("\n\n".join(format_report(r) for r in reps))


if __name__ == "__main__":
    main()
