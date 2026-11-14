"""The worker's schedule: a small UTC cron matcher plus the job table.

The job -> cron table is copied exactly from the GitHub Actions workflows it
replaces (pinned by tests/fixtures/workflows_2026-11-14). No croniter: we only
need ``N``, ``*``, ``a-b`` and ``a,b``, so anything else is refused loudly
rather than silently misread.

Documented choices:
* Day of week is 0-6 with 0 = Sunday; 7 is REJECTED (no schedule uses it).
* When BOTH day-of-month and day-of-week are restricted, the standard cron OR
  rule applies (either matching fires).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

UTC = timezone.utc

SCHEDULE: dict[str, str] = {
    "equity": "30 21 * * 1-5",
    "fx": "0 23 * * 1-5",
    "daytrader": "7 0-22 * * 1-5",
    "swarm": "0 2 1 * *",
    "monthly_report": "0 3 1 * *",
    "gitsync": "45 23 * * *",
}

WORKFLOW_OF = {
    "equity": "paper-trade.yml",
    "fx": "fx-paper.yml",
    "daytrader": "day-paper.yml",
    "swarm": "fx-swarm.yml",
    "monthly_report": "monthly-report.yml",
}

# How late a missed run may still be made up. The hourly daytrader is never
# caught up: a stale hourly bar is worse than a skipped one.
CATCH_UP: dict[str, timedelta | None] = {
    job: (None if job == "daytrader" else timedelta(hours=6)) for job in SCHEDULE
}

_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]  # min hour dom month dow
_SEARCH_DAYS = 366


def _field(text: str, lo: int, hi: int) -> frozenset[int]:
    out: set[int] = set()
    for part in text.split(","):
        if "/" in part:
            raise ValueError(f"cron steps are not supported: {text!r}")
        if part == "*":
            if text != "*":
                raise ValueError(f"bad cron field: {text!r}")
            return frozenset(range(lo, hi + 1))
        a, dash, b = part.partition("-")
        try:
            start = int(a)
            end = int(b) if dash else start
        except ValueError:
            raise ValueError(f"bad cron field: {text!r}") from None
        if not (lo <= start <= end <= hi) or not a.isdigit() or (dash and not b.isdigit()):
            raise ValueError(f"cron value out of range {lo}-{hi}: {text!r}")
        out.update(range(start, end + 1))
    return frozenset(out)


def _parse(expr: str) -> tuple[list[frozenset[int]], bool, bool]:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron needs exactly 5 fields, got {len(parts)}: {expr!r}")
    sets = [_field(p, lo, hi) for p, (lo, hi) in zip(parts, _RANGES)]
    return sets, parts[2] != "*", parts[4] != "*"


def _utc(when: datetime) -> datetime:
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return when.astimezone(UTC)


def _day_ok(sets: list[frozenset[int]], dom_r: bool, dow_r: bool, d: datetime) -> bool:
    if d.month not in sets[3]:
        return False
    dom = d.day in sets[2]
    dow = (d.weekday() + 1) % 7 in sets[4]
    return (dom or dow) if (dom_r and dow_r) else (dom and dow)


def matches(expr: str, when: datetime) -> bool:
    """True when ``when`` (any tz-aware datetime, read in UTC) fires ``expr``."""
    sets, dom_r, dow_r = _parse(expr)
    t = _utc(when)
    return (t.minute in sets[0] and t.hour in sets[1]
            and _day_ok(sets, dom_r, dow_r, t))


def next_fire(expr: str, after: datetime) -> datetime:
    """First whole minute strictly after ``after`` matching ``expr`` (UTC)."""
    sets, dom_r, dow_r = _parse(expr)
    start = _utc(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day0 = start.replace(hour=0, minute=0)
    for i in range(_SEARCH_DAYS + 1):
        day = day0 + timedelta(days=i)
        if not _day_ok(sets, dom_r, dow_r, day):
            continue
        for h in sorted(sets[1]):
            for m in sorted(sets[0]):
                cand = day.replace(hour=h, minute=m)
                if cand >= start:
                    return cand
    raise ValueError(f"no fire time within {_SEARCH_DAYS} days for {expr!r}")
