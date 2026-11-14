"""The always-on scheduler: ``python -m trading_algo.worker`` (the loop) or
``python -m trading_algo.worker run <job>`` (one job now, by hand).

Exactly one worker leads (a session-level advisory lock on its OWN connection,
never ``pg_store.shared()``, which the runner may reset); it runs every due job
one at a time in SCHEDULE order, is honest about what a restart cut off (those
runs are marked ``abandoned`` and alerted, never silently re-run), and exits
non-zero if it can no longer prove it is the leader so Railway restarts it.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import traceback
from datetime import UTC, datetime, timedelta

from trading_algo import notifications, pg_store
from trading_algo.worker.jobs import build_jobs
from trading_algo.worker.runner import run_job
from trading_algo.worker.schedule import CATCH_UP, SCHEDULE, matches, next_fire

CHUNK_SECONDS = 60          # longest single sleep, so a signal is never ignored for long
LEADER_POLL_SECONDS = 30
BACKOFF_START, BACKOFF_CAP = 5, 60
# libpq TCP keepalives, so a half-dead network drops the lock-holding session
# promptly: https://www.postgresql.org/docs/16/libpq-connect.html#LIBPQ-KEEPALIVES
_KEEPALIVES = "keepalives=1&keepalives_idle=30&keepalives_interval=10&keepalives_count=3"

_stop = threading.Event()   # set by SIGTERM/SIGINT; checked between jobs


def _now() -> datetime:
    return datetime.now(UTC)


def _sleep(seconds: float) -> None:
    _stop.wait(seconds)     # returns at once when a signal sets the event


def _log(msg: str) -> None:
    print(f"[worker] {msg}", flush=True)


def _on_signal(signum, frame) -> None:
    _log(f"received {signal.Signals(signum).name}; stopping after the current job")
    _stop.set()


def mode() -> str:
    return os.environ.get("WORKER_MODE", "trial")


def active_jobs() -> list[str]:
    return [j for j in SCHEDULE if mode() == "live" or j != "gitsync"]


def last_slots(conn) -> dict[str, datetime | None]:
    """Latest recorded slot per job (abandoned rows count: they are not re-run)."""
    out: dict[str, datetime | None] = dict.fromkeys(SCHEDULE)
    for job, slot in conn.execute("SELECT job, max(slot) FROM job_runs GROUP BY job").fetchall():
        out[job] = slot
    return out


def _latest_slot(job: str, now: datetime, window: timedelta) -> datetime | None:
    t = now.astimezone(UTC).replace(second=0, microsecond=0)
    for back in range(int(window.total_seconds() // 60) + 1):
        cand = t - timedelta(minutes=back)
        if matches(SCHEDULE[job], cand):
            return cand
    return None


def due_catchups(now: datetime, last: dict[str, datetime | None],
                 jobs: list[str]) -> list[tuple[str, datetime]]:
    """Missed slots still inside their catch-up window, one per job, in SCHEDULE order.

    A job whose latest recorded slot is the same or LATER (e.g. a manual run
    after the miss) is not caught up."""
    out = []
    for job in (j for j in SCHEDULE if j in jobs):
        window = CATCH_UP.get(job)
        if window is None:
            continue
        slot = _latest_slot(job, now, window)
        seen = last.get(job)
        if slot is not None and (seen is None or seen < slot):
            out.append((job, slot))
    return out


def mark_abandoned(conn) -> list[tuple[str, datetime]]:
    """Every 'running' row becomes 'abandoned'. Only safe while holding the leader lock."""
    rows = conn.execute(
        "UPDATE job_runs SET status = 'abandoned', finished_at = now() "
        "WHERE status = 'running' RETURNING job, slot").fetchall()
    return sorted(((r[0], r[1]) for r in rows), key=lambda r: (r[1], r[0]))


def next_due(now: datetime, jobs: list[str]) -> tuple[datetime, list[str]]:
    """The soonest fire time across ``jobs`` and every job due then, in SCHEDULE order."""
    fires = {j: next_fire(SCHEDULE[j], now) for j in jobs}
    when = min(fires.values())
    order = list(SCHEDULE)
    return when, sorted((j for j, f in fires.items() if f == when), key=order.index)


def _leader_url() -> str:
    url = os.environ["DATABASE_URL"]
    if "://" in url:
        return url + ("&" if "?" in url else "?") + _KEEPALIVES
    return url + " " + _KEEPALIVES.replace("&", " ")


def _acquire_leadership():
    """Connect, migrate and win the leader lock, retrying; None if stopped first.

    The returned connection IS the lock: keep it open for the process lifetime."""
    conn, delay = None, BACKOFF_START
    while not _stop.is_set():
        try:
            if conn is None:
                conn = pg_store.connect(_leader_url())
                pg_store.migrate(conn)
            if pg_store.try_leader(conn):
                return conn
            _log("waiting for the previous worker to stop")
            _sleep(LEADER_POLL_SECONDS)
        except Exception as exc:
            _log(f"database not ready ({exc!r}); retrying in {delay} s")
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            _sleep(delay)
            delay = min(delay * 2, BACKOFF_CAP)
    if conn is not None:
        conn.close()
    return None


def _announce_abandoned() -> None:
    for job, slot in mark_abandoned(pg_store.shared()):
        when = f"{slot.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        notifications.notify(
            "worker_job_interrupted",
            f"{job} at {when} was cut off by a restart. It was not re-run; run it by hand if needed: "
            f"railway ssh --service worker -- python -m trading_algo.worker run {job}",
            level="error", job=job, slot=slot.isoformat())


def _run(name: str, slot: datetime) -> None:
    """Run one job; whatever it does, the loop survives."""
    try:
        res = run_job(build_jobs()[name], slot)   # conn=None: the runner owns its connection
        _log(f"{name} {slot:%Y-%m-%d %H:%M} UTC: " + ("already claimed, skipped" if res is None else res.status))
    except Exception:
        _log(f"{name} {slot:%Y-%m-%d %H:%M} UTC raised; the loop continues:\n{traceback.format_exc()}")


def _sleep_until(target: datetime) -> None:
    while not _stop.is_set():
        remaining = (target - _now()).total_seconds()
        if remaining <= 0:
            return
        _sleep(min(CHUNK_SECONDS, remaining))


def _leader_alive(conn) -> bool:
    try:
        conn.execute("SELECT 1")
        return True
    except Exception:
        _log("lost the database connection that holds the scheduler lock — "
             "exiting so Railway restarts the worker")
        return False


def _loop(max_iter: int | None) -> int:
    leader = _acquire_leadership()
    if leader is None:
        return 0
    try:
        started = _now()
        jobs = active_jobs()
        try:
            _announce_abandoned()
            catchups = due_catchups(started, last_slots(pg_store.shared()), jobs)
        except Exception as exc:
            _log(f"could not read the run history at startup ({exc!r}); exiting so Railway restarts the worker")
            return 1
        for name, slot in catchups:
            if _stop.is_set():
                return 0
            _log(f"catching up {name} for {slot:%Y-%m-%d %H:%M} UTC")
            _run(name, slot)
        cursor, done = started, 0   # a slot that passes during a long job is still run, late
        while not _stop.is_set() and (max_iter is None or done < max_iter):
            when, names = next_due(cursor, jobs)
            _sleep_until(when)
            if _stop.is_set():
                break
            if not _leader_alive(leader):
                return 1
            for name in names:
                if _stop.is_set():
                    break
                _run(name, when)
            cursor, done = when, done + 1
        return 0
    finally:
        leader.close()   # releases the lock


def _manual(job: str) -> int:
    if job not in SCHEDULE:
        print(f"unknown job {job!r}; choose one of: {', '.join(SCHEDULE)}", file=sys.stderr)
        return 1
    if job == "gitsync" and mode() != "live":
        print("gitsync is not run in trial mode (WORKER_MODE is not 'live')", file=sys.stderr)
        return 1
    slot = _now().astimezone(UTC).replace(second=0, microsecond=0)
    res = run_job(build_jobs()[job], slot, manual=True)
    if res is None:
        print(f"{job}: this minute ({slot:%Y-%m-%d %H:%M} UTC) was already claimed; try again next minute")
        return 1
    print(f"{job}: status={res.status} verdict={res.verdict}")
    return 0 if res.status == "ok" else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading_algo.worker")
    ap.add_argument("--max-iter", type=int, default=None, help="stop after N scheduled batches (tests)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run", help="run one job now").add_argument("job")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        return _manual(args.job)
    _stop.clear()
    previous = {s: signal.signal(s, _on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        return _loop(args.max_iter)
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


if __name__ == "__main__":
    sys.exit(main())
