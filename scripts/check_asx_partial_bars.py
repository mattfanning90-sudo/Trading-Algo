"""Did GitHub's late runs save half-finished ASX days?

For each scheduled `paper-trade.yml` run since a date, reads the book that run
committed and flags it when the run started while the ASX was open (10:00-16:00
Sydney, weekdays) and the newest ASX price it saved is dated that same day.

    python scripts/check_asx_partial_bars.py --since 2026-12-07

Read-only: needs `gh` and an up-to-date `origin/main` (`git fetch origin main`).
"""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")
BOOK = "state/paper_state_full.json"


def _out(*cmd: str) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def _utc(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def is_partial(started: datetime, price_date: str) -> bool:
    local = started.astimezone(SYDNEY)
    return local.weekday() < 5 and 10 <= local.hour < 16 and price_date == local.date().isoformat()


def main() -> None:
    ap = argparse.ArgumentParser(description="Flag GitHub runs that saved an unfinished ASX day")
    ap.add_argument("--since", required=True, help="YYYY-MM-DD (UTC)")
    since = ap.parse_args().since
    runs = json.loads(_out("gh", "run", "list", "--workflow", "paper-trade.yml", "--limit", "200",
                           "--json", "startedAt,updatedAt,conclusion"))
    saves = [line.split() for line in _out(
        "git", "log", "origin/main", f"--since={since}", "--format=%h %cI", "--", BOOK).splitlines()]
    flagged = checked = 0
    for run in sorted(runs, key=lambda r: r["startedAt"]):
        start, end = _utc(run["startedAt"]), _utc(run["updatedAt"])
        sha = next((s for s, at in saves if start <= _utc(at) <= end), None)
        if run["startedAt"][:10] < since or sha is None:
            continue
        price_date = json.loads(_out("git", "show", f"{sha}:{BOOK}"))["sleeves"]["ASX"]["last_status"]["date"]
        hit = is_partial(start, price_date)
        checked, flagged = checked + 1, flagged + hit
        print(f"{sha}  {start.astimezone(SYDNEY):%a %d %b %H:%M} Sydney  ASX price date {price_date}"
              f"{'  HALF-FINISHED DAY' if hit else ''}")
    print(f"{flagged} of {checked} runs saved a half-finished ASX day")


if __name__ == "__main__":
    main()
