"""Reconstruct each equity book's local-currency marks from git history.

The paper books kept only AUD sleeve values and their LATEST fx_snapshot, so the
local-currency value behind an old mark is gone from the live state. It is not
gone from git: the schedulers commit the state after every run, and each commit
carries the snapshot the run valued with. For a row first appearing in commit C,

    local = AUD value / C.fx_snapshot[ccy]

is exact (to the row's 2-dp rounding), because paper_trade values every sleeve at
`fx.base_per_local(snap)` and saves `{**prev, **snap}` — the same rates.

Two guards keep it honest:
  * a row is taken ONLY from the commit where it first appears, and only when it
    is the single new row in that commit — if two runs landed in one commit, the
    earlier row's rate was overwritten and that row is skipped (a gap, not a
    guess);
  * the row's AUD value must equal the CURRENT book's row for that date, so a
    since-reset incarnation of the same account name can never leak in.

Writes state/local_history_{account}.json (a file no scheduler writes). Idempotent;
re-run any time to extend it. Needs full history: `git fetch --unshallow`.

    python scripts/backfill_local_history.py            # every equity book
    python scripts/backfill_local_history.py --account full
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from trading_algo import config as cfg  # noqa: E402
from trading_algo import fx, local_perf  # noqa: E402


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True,
                          text=True).stdout


def history(path: str) -> list[dict]:
    """Every committed version of `path`, oldest first (unparseable skipped)."""
    out = []
    for sha in reversed(_git("log", "--format=%H", "--", path).split()):
        try:
            out.append(json.loads(_git("show", f"{sha}:{path}")))
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue
    return out


def reconstruct(versions: list[dict], current: dict) -> tuple[list[dict], list[str]]:
    """Local rows for `current`'s sleeve_history dates, from committed versions.

    Returns (rows, skipped_dates)."""
    want = {r["date"]: r for r in current.get("sleeve_history") or []}
    ccy = {k: sl["currency"] for k, sl in current["sleeves"].items()}
    base = current.get("base_currency", cfg.BASE_CURRENCY)
    seen: set[str] = set()
    rows: dict[str, dict] = {}
    for v in versions:
        hist = v.get("sleeve_history") or []
        new = [r for r in hist if r.get("date") not in seen]
        seen.update(r.get("date") for r in hist)
        if len(new) != 1 or new[0] is not hist[-1]:
            continue
        r = new[0]
        cur = want.get(r["date"])
        keys = [k for k in ccy if k in r]
        if cur is None or not keys or any(cur.get(k) != r[k] for k in keys):
            continue                                   # another incarnation
        snap = v.get("fx_snapshot") or {}
        rates = {k: fx.base_per_local(snap, ccy[k], base) for k in keys}
        if any(x is None for x in rates.values()):
            continue
        rows[r["date"]] = {"date": r["date"],
                           "values": {k: round(r[k] / rates[k], 2) for k in keys},
                           "fx": rates, "source": "git-backfill"}
    skipped = sorted(set(want) - set(rows))
    return [rows[d] for d in sorted(rows)], skipped


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Backfill local-currency sleeve marks")
    ap.add_argument("--account", default=None, help="default: every equity book")
    a = ap.parse_args(argv)
    if _git("rev-parse", "--is-shallow-repository").strip() == "true":
        raise SystemExit("shallow clone: run `git fetch --unshallow` first")
    state_dir = local_perf.state_dir()
    rel = os.path.relpath(state_dir, _git("rev-parse", "--show-toplevel").strip())
    accts = [a.account] if a.account else local_perf._equity_accounts(state_dir)
    for acct in accts:
        current = local_perf._load(acct)
        rows, skipped = reconstruct(history(f"{rel}/paper_state_{acct}.json"), current)
        with open(local_perf.backfill_path(acct, state_dir), "w") as f:
            json.dump({"account": acct, "rows": rows,
                       "note": "reconstructed from git history; see "
                               "scripts/backfill_local_history.py"}, f, indent=1)
            f.write("\n")
        print(f"{acct:13s} {len(rows)} rows"
              + (f", skipped {len(skipped)}: {', '.join(skipped)}" if skipped else ""))


if __name__ == "__main__":
    main()
