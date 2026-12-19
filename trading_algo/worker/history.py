"""Run history from ``job_runs``: did every run start on time, did the day trader
get its 23 weekday runs (the trial's pass/fail bar), how is each job right now.

Takes a connection from ``pg_store`` and never imports psycopg. Prints a plain
table: ``python -m trading_algo.worker.history --since 2026-11-17``.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from trading_algo.worker.schedule import SCHEDULE, next_fire

MAX_DELAY_MIN = 10.0        # trial bar: a scheduled run may start at most this late
DAYTRADER_PER_DAY = 23      # hours 00:07-22:07 UTC on a weekday
MIN_WEEKDAYS = 3            # the trial needs at least this many complete weekdays
LATE_AFTER = timedelta(minutes=15)
MISSED_AFTER = timedelta(hours=2)
SYDNEY = ZoneInfo("Australia/Sydney")


def _now() -> datetime:
    return datetime.now(UTC)


def _secs(slot: datetime, started: datetime) -> float:
    return (started - slot).total_seconds()


def _delay(slot: datetime, started: datetime) -> float:
    return round((started - slot).total_seconds() / 60, 1)


def punctuality(conn, since: datetime) -> list[dict]:
    """One row per run with slot >= ``since``, oldest first."""
    rows = conn.execute(
        "SELECT job, slot, started_at, status, verdict, manual FROM job_runs "
        "WHERE slot >= %s ORDER BY slot, job", (since,)).fetchall()
    return [{"job": j, "slot": s, "started_at": st, "delay_minutes": _delay(s, st),
             "delay_seconds": _secs(s, st), "status": status, "verdict": v, "manual": bool(m)}
            for j, s, st, status, v, m in rows]


def daytrader_counts(conn, since: datetime, now: datetime | None = None) -> dict[date, int]:
    """Scheduled (non-manual) day-trader runs per COMPLETE UTC weekday, from
    ``since`` to yesterday. Today's partial day and weekends are left out; a
    weekday with no runs is present with 0."""
    today = (now or _now()).astimezone(UTC).date()
    first = since.astimezone(UTC).date()
    days = [first + timedelta(days=i) for i in range((today - first).days)]
    days = [d for d in days if d.weekday() < 5]
    if not days:
        return {}
    start = datetime.combine(days[0], time(), tzinfo=UTC)
    end = datetime.combine(days[-1] + timedelta(days=1), time(), tzinfo=UTC)
    got = conn.execute(
        "SELECT (slot AT TIME ZONE 'UTC')::date, count(*) FROM job_runs "
        "WHERE job = 'daytrader' AND NOT manual AND slot >= %s AND slot < %s GROUP BY 1",
        (start, end)).fetchall()
    have = {d: int(n) for d, n in got}
    return {d: have.get(d, 0) for d in days}


def missing_slots(conn, since: datetime, now: datetime, jobs: list[str] | None = None) -> list[str]:
    """One line per expected slot of an active non-daytrader job, in [since, now - 10 min],
    with no scheduled (non-manual) row. The worker writes no row for a slot it skipped
    as too late, so lateness checks on existing rows alone would never see it."""
    if jobs is None:
        from trading_algo.worker.__main__ import active_jobs
        jobs = active_jobs()
    end = now.astimezone(UTC) - timedelta(minutes=MAX_DELAY_MIN)
    have = {(j, s) for j, s in conn.execute(
        "SELECT job, slot FROM job_runs WHERE NOT manual AND slot >= %s AND slot <= %s",
        (since, end)).fetchall()}
    out: list[tuple[datetime, str]] = []
    for job in jobs:
        if job == "daytrader":
            continue
        slot = next_fire(SCHEDULE[job], since.astimezone(UTC) - timedelta(minutes=1))
        while slot <= end:
            if (job, slot) not in have:
                out.append((slot, f"{job} slot {slot:%Y-%m-%d %H:%M} UTC never started"))
            slot = next_fire(SCHEDULE[job], slot)
    return [line for _, line in sorted(out)]


def trial_verdict(rows: list[dict], counts: dict[date, int], missing: Sequence[str] = ()) -> list[str]:
    """Failures against the trial bar; empty means pass. Manual runs are not
    scheduled starts, so they are not judged for lateness or failure."""
    out = []
    if len(counts) < MIN_WEEKDAYS:
        out.append(f"only {len(counts)} complete weekday(s) in the window (the trial needs {MIN_WEEKDAYS})")
    for r in rows:
        if r.get("manual"):
            continue
        when = f"{r['slot'].astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        secs = r.get("delay_seconds", r["delay_minutes"] * 60)
        if secs > MAX_DELAY_MIN * 60:
            out.append(f"{r['job']} slot {when} started {r['delay_minutes']} min late "
                       f"(limit {MAX_DELAY_MIN:g})")
        if r.get("status") in ("failed", "abandoned"):
            out.append(f"{r['job']} {when} {r['status']}")
    out.extend(missing)
    for d in sorted(counts):
        if counts[d] < DAYTRADER_PER_DAY:
            out.append(f"daytrader on {d} had {counts[d]} runs (needs {DAYTRADER_PER_DAY})")
    return out


def prev_slot(expr: str, now: datetime) -> datetime | None:
    """Latest fire time <= ``now`` for a cron ``expr``, or None within ~14 months."""
    now = now.astimezone(UTC).replace(second=0, microsecond=0)
    for days in (2, 10, 40, 400):
        cur: datetime | None = None
        fire = next_fire(expr, now - timedelta(days=days) - timedelta(minutes=1))
        while fire <= now:
            cur, fire = fire, next_fire(expr, fire)
        if cur is not None:
            return cur
    return None


def job_health(conn, now: datetime, jobs: list[str] | None = None) -> list[dict]:
    """Per job: judged on its most recent slot <= ``now``. ``failed`` (failed or
    abandoned), ``ok`` (ran or running, or the slot is under 15 min old), ``late``
    (15 min to 2 h, no run), ``missed`` (2 h or more, no run - which is also how a
    slot the loop skipped as too late reads).

    History starts at the earliest slot in ``job_runs`` (any job): a slot before it,
    or any slot while the table is empty, is not judged and reads as no slot at all
    (``ok``, ``last_slot`` None), so a fresh database never shows every job as missed.
    ``last_started_at`` is when the judged slot's run started (None if it has none)."""
    if jobs is None:
        from trading_algo.worker.__main__ import active_jobs
        jobs = active_jobs()
    first = conn.execute("SELECT min(slot) FROM job_runs").fetchone()[0]
    out = []
    for job in jobs:
        slot = prev_slot(SCHEDULE[job], now)
        if slot is not None and (first is None or slot < first):
            slot = None                    # before history began: nothing to judge
        status = started = None
        if slot is not None:
            row = conn.execute("SELECT status, started_at FROM job_runs WHERE job = %s AND slot = %s",
                               (job, slot)).fetchone()
            if row:
                status, started = row
        if status in ("failed", "abandoned"):
            state = "failed"
        elif status in ("ok", "running") or slot is None:
            state = "ok"
        else:
            age = now - slot
            state = "missed" if age >= MISSED_AFTER else "late" if age >= LATE_AFTER else "ok"
        out.append({"job": job, "state": state, "last_slot": slot, "last_status": status,
                    "last_started_at": started})
    return out


def recent_runs(conn, limit: int = 200) -> list[dict]:
    """Newest first, without the log (up to 200k chars each); see ``run_log``.

    The newest ``limit`` runs plus EVERY monthly report: its log is the report,
    and ``limit`` covers little more than a week."""
    rows = conn.execute(
        "SELECT id, job, slot, started_at, finished_at, status, verdict, manual FROM job_runs "
        "WHERE job = 'monthly_report' OR id IN "
        "(SELECT id FROM job_runs ORDER BY slot DESC, id DESC LIMIT %s) "
        "ORDER BY slot DESC, id DESC", (limit,)).fetchall()
    return [{"id": i, "job": j, "slot": s, "started_at": st, "finished_at": f,
             "delay_minutes": _delay(s, st), "status": status, "verdict": v, "manual": bool(m)}
            for i, j, s, st, f, status, v, m in rows]


def run_log(conn, run_id: int) -> str | None:
    row = conn.execute("SELECT log FROM job_runs WHERE id = %s", (run_id,)).fetchone()
    return row[0] if row else None


def _fmt(rows: list[dict]) -> str:
    head = ("Job", "Due UTC", "Due Sydney", "Started", "Late by (min)", "Result", "Audit")
    body = []
    for r in sorted(rows, key=lambda r: r["slot"], reverse=True):
        s = r["slot"]
        body.append((r["job"] + (" (manual)" if r["manual"] else ""),
                     f"{s.astimezone(UTC):%Y-%m-%d %H:%M}", f"{s.astimezone(SYDNEY):%Y-%m-%d %H:%M}",
                     f"{r['started_at'].astimezone(UTC):%H:%M:%S}", f"{r['delay_minutes']:.1f}",
                     r["status"], r["verdict"] or "-"))
    widths = [max(len(str(x[i])) for x in [head, *body]) for i in range(len(head))]
    return "\n".join("  ".join(str(c).ljust(w) for c, w in zip(line, widths)).rstrip()
                     for line in [head, *body])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading_algo.worker.history")
    ap.add_argument("--since", required=True, help="YYYY-MM-DD (UTC)")
    args = ap.parse_args(argv)
    since = datetime.combine(date.fromisoformat(args.since), time(), tzinfo=UTC)
    from trading_algo import pg_store
    try:
        conn = pg_store.shared()
    except KeyError:
        print("DATABASE_URL is not set — point it at the worker database", file=sys.stderr)
        return 2
    now = _now()
    rows = punctuality(conn, since)
    counts = daytrader_counts(conn, since, now=now)
    print(_fmt(rows))
    print("\nDay-trader runs per weekday (need %d):" % DAYTRADER_PER_DAY)
    for d in sorted(counts):
        print(f"  {d}  {counts[d]}")
    fails = trial_verdict(rows, counts, missing_slots(conn, since, now))
    print()
    print("TRIAL PASS" if not fails else "\n".join(["TRIAL FAIL"] + fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
