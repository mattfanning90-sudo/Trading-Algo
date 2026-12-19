"""Record the opening cash of the four equity books opened on 2026-11-13.

New books store `opening_cash` when they open (`paper_trade.init_account`). These
four opened before that, so the audit estimates it at today's exchange rate and
reports a moved rate as missing cash. This adds the missing number and changes
nothing else. Re-running is safe.

    python scripts/record_opening_cash.py            # check, write nothing
    python scripts/record_opening_cash.py --apply
    python scripts/record_opening_cash.py --undo     # take it out again

A book is written only if replaying its whole trade record from the number gives
the cash it holds today; otherwise it is refused and left as it is.
"""
from __future__ import annotations

import argparse
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trading_algo import paper_trade, storage, verify  # noqa: E402

ACCOUNTS = ("full", "small", "ultra", "experimental")
OPENED_ON = "2026-11-13"
# AUD per 1 unit, saved by the run that opened the books:
#   git show 44c695a:state/paper_state_full.json   -> fx_snapshot
OPENING_RATES = {"AUD": 1.0, "USD": 1.4709001017702126,
                 "GBP": 1.9493176953057103, "CAD": 1.0318745937626546}


def with_opening_cash(account: str, state: dict) -> dict:
    """A copy of the book with every sleeve's `opening_cash`, or SystemExit."""
    history = state.get("equity_history") or [[None]]
    if history[0][0] != OPENED_ON:
        raise SystemExit(f"{account}: opened {history[0][0]}, not {OPENED_ON} — refused")
    out = copy.deepcopy(state)
    for key, sleeve in out["sleeves"].items():
        sleeve.setdefault("opening_cash", out["initial_capital_base"]
                          * out["allocations"][key] / OPENING_RATES[sleeve["currency"]])
    wrong = verify.reconcile_equity(account, out)
    if wrong:
        raise SystemExit(f"{account}: refused — " + "; ".join(f.message for f in wrong))
    return out


def without_opening_cash(account: str, state: dict) -> dict:
    out = copy.deepcopy(state)
    for sleeve in out["sleeves"].values():
        sleeve.pop("opening_cash", None)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Record the live books' opening cash")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--apply", action="store_true")
    what.add_argument("--undo", action="store_true")
    args = ap.parse_args(argv)
    change = without_opening_cash if args.undo else with_opening_cash
    for account in ACCOUNTS:
        with storage.account_lock(account, lock_dir=os.path.abspath(paper_trade.STATE_DIR)):
            before = paper_trade.load_state(account)
            after = change(account, before)
            if after != before and (args.apply or args.undo):
                paper_trade.save_state(account, after)
        shown = {k: round(s["opening_cash"], 2) for k, s in after["sleeves"].items()
                 if "opening_cash" in s}
        print(f"{account}: {'saved' if args.apply or args.undo else 'would save'} {shown}"
              if after != before else f"{account}: nothing to change")


if __name__ == "__main__":
    main()
