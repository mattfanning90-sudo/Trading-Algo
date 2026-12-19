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
import time
import traceback
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from trading_algo import notifications
from trading_algo.worker.jobs import build_jobs
from trading_algo.worker.runner import run_job
from trading_algo.worker.schedule import CATCH_UP, SCHEDULE, matches, next_fire

CHUNK_SECONDS = 60          # longest single sleep, so a signal is never ignored for long
LEADER_POLL_SECONDS = 30
BACKOFF_START, BACKOFF_CAP = 5, 60
# TCP keepalives on BOTH ends of the lock connection. The lock lives on the
# database server, which only frees it when it notices the worker is gone, so
# the server-side settings matter most (their defaults wait ~2 h):
# https://www.postgresql.org/docs/16/runtime-config-connection.html
# Client side (libpq): https://www.postgresql.org/docs/16/libpq-connect.html#LIBPQ-KEEPALIVES
_KEEPALIVES = {"keepalives": "1", "keepalives_idle": "30", "keepalives_interval": "10",
               "keepalives_count": "3"}
_SERVER_OPTIONS = "-c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 -c tcp_keepalives_count=3"
OUTAGE_ALERT_AFTER = timedelta(minutes=5)
# A job run later than this after its slot is skipped, not run late: the day
# trader gets at most one run per hourly bar; the rest use their catch-up window.
LATE_WINDOW: dict[str, timedelta | None] = {"daytrader": timedelta(minutes=50)}

# Set by SIGTERM/SIGINT. The handler does nothing else: printing or locking in a
# handler can re-enter the runner's own stdout write and kill the job it is running.
_signum: int | None = None
_logged_signal = False


class _Fatal(Exception):
    """Startup cannot succeed by waiting (bad config, bad credentials)."""


def _now() -> datetime:
    return datetime.now(UTC)


def _sleep(seconds: float) -> None:
    """Sleep in <= 1 s ticks so a signal is noticed within a second."""
    end = time.monotonic() + seconds
    while _signum is None and (left := end - time.monotonic()) > 0:
        time.sleep(min(1.0, left))


def _stopping() -> bool:
    """True once a signal arrived; logs it (once) from here, a safe point."""
    global _logged_signal
    if _signum is None:
        return False
    if not _logged_signal:
        _logged_signal = True
        _log(f"received {signal.Signals(_signum).name} - exiting after the current job")
    return True


def _log(msg: str) -> None:
    print(f"[worker] {msg}", flush=True)


def _on_signal(signum, frame) -> None:
    global _signum
    _signum = signum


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
    order = list(SCHEDULE)
    return sorted(out, key=lambda js: (js[1], order.index(js[0])))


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
    """DATABASE_URL plus keepalives, merged with any ``options`` it already carries."""
    url = os.environ["DATABASE_URL"]
    if "://" not in url:   # key=value DSN
        extra = " ".join(f"{k}={v}" for k, v in _KEEPALIVES.items())
        return f"{url} {extra} options='{_SERVER_OPTIONS}'" if "options" not in url else f"{url} {extra}"
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    options = " ".join(v for k, v in query if k == "options")
    query = [(k, v) for k, v in query if k != "options"] + list(_KEEPALIVES.items())
    query.append(("options", f"{options} {_SERVER_OPTIONS}".strip()))
    return urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))


def _outage_alert(down_since: datetime, now: datetime) -> None:
    due, names = next_due(down_since, active_jobs())
    notifications.notify(
        "worker_db_unreachable",
        f"The database has been unreachable since {down_since:%H:%M} UTC, so the worker cannot run "
        f"or record jobs ({', '.join(names)} next due {due:%H:%M} UTC). It keeps retrying.",
        level="error", since=down_since.isoformat())


def _acquire_leadership():
    """Connect, migrate and win the leader lock, retrying; None if stopped first.

    The returned connection IS the lock: keep it open for the process lifetime.
    Only "database unreachable" is retried; anything else raises ``_Fatal``."""
    from trading_algo import pg_store
    conn, delay = None, BACKOFF_START
    down_since: datetime | None = None
    alerted = False
    while not _stopping():
        try:
            if conn is None:
                conn = pg_store.connect(_leader_url())
                pg_store.migrate(conn)
            down_since, alerted, delay = None, False, BACKOFF_START
            if pg_store.try_leader(conn):
                return conn
            _log("waiting for the previous worker to stop")
            _sleep(LEADER_POLL_SECONDS)
        except Exception as exc:
            if isinstance(exc, KeyError) and exc.args == ("DATABASE_URL",):
                raise _Fatal("DATABASE_URL is not set") from exc
            if not pg_store.is_unreachable(exc):
                raise _Fatal(f"cannot start: {exc!r}") from exc
            now = _now()
            down_since = down_since or now
            if not alerted and (now - down_since >= OUTAGE_ALERT_AFTER
                                or next_due(down_since, active_jobs())[0] <= now):
                alerted = True
                _outage_alert(down_since, now)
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
    from trading_algo import pg_store
    for job, slot in mark_abandoned(pg_store.shared()):
        when = f"{slot.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        notifications.notify(
            "worker_job_interrupted",
            f"{job} at {when} was cut off by a restart. It was not re-run; run it by hand if needed: "
            f"railway ssh --service worker -- python -m trading_algo.worker run {job}",
            level="error", job=job, slot=slot.isoformat())


def _hm(delta: timedelta) -> str:
    mins = int(delta.total_seconds() // 60)
    return f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"


def _run(name: str, slot: datetime) -> None:
    """Run one job unless its slot is too stale; whatever it does, the loop survives."""
    window = LATE_WINDOW[name] if name in LATE_WINDOW else CATCH_UP.get(name)
    late = _now() - slot
    if window is not None and late > window:
        msg = (f"The {name} job due {slot:%H:%M} UTC on {slot:%Y-%m-%d} was skipped: the worker only "
               f"got to it {_hm(late)} late (limit {_hm(window)}), and a stale run is worse than none.")
        _log(msg)
        notifications.notify("worker_job_skipped", msg, level="warning", job=name, slot=slot.isoformat())
        return
    try:
        res = run_job(build_jobs()[name], slot)   # conn=None: the runner owns its connection
        _log(f"{name} {slot:%Y-%m-%d %H:%M} UTC: " + ("already claimed, skipped" if res is None else res.status))
    except Exception:
        _log(f"{name} {slot:%Y-%m-%d %H:%M} UTC raised; the loop continues:\n{traceback.format_exc()}")


def _ping(conn) -> bool:
    try:
        conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def _lost(names: list[str], when: datetime) -> bool:
    """Say plainly that the lock connection is gone; always returns False (not alive)."""
    _log("lost the database connection that holds the scheduler lock — "
         "exiting so Railway restarts the worker")
    notifications.notify(
        "worker_db_unreachable",
        f"The worker lost its database connection, so it is restarting. The {', '.join(names)} job"
        f"{'s' if len(names) > 1 else ''} due {when:%H:%M} UTC on {when:%Y-%m-%d} may run late or be skipped.",
        level="error", jobs=names, slot=when.isoformat())
    return False


def _sleep_until(target: datetime, leader, names: list[str]) -> bool:
    """Sleep to ``target`` in <= 60 s chunks, pinging the lock connection after each,
    so a dead connection forces the restart BEFORE the slot. False if it died."""
    while not _stopping():
        remaining = (target - _now()).total_seconds()
        if remaining <= 0:
            return True
        _sleep(min(CHUNK_SECONDS, remaining))
        if _signum is None and not _ping(leader):
            return _lost(names, target)
    return True


def _loop(max_iter: int | None) -> int:
    from trading_algo import pg_store
    try:
        leader = _acquire_leadership()
    except _Fatal as exc:
        _log(f"{exc}; exiting")
        return 1
    if leader is None:
        return 0
    try:
        started = _now()
        jobs = active_jobs()
        _log(f"leader acquired; mode={mode()}; jobs={','.join(jobs)}")
        try:
            _announce_abandoned()
            catchups = due_catchups(started, last_slots(pg_store.shared()), jobs)
        except Exception as exc:
            _log(f"could not read the run history at startup ({exc!r}); exiting so Railway restarts the worker")
            return 1
        for name, slot in catchups:
            if _stopping():
                return 0
            if not _ping(leader):
                _lost([name], slot)
                return 1
            _log(f"catching up {name} for {slot:%Y-%m-%d %H:%M} UTC")
            _run(name, slot)
        cursor, done = started, 0   # a slot that passes during a long job is still run, late
        while not _stopping() and (max_iter is None or done < max_iter):
            when, names = next_due(cursor, jobs)
            _log(f"next: {','.join(names)} at {when.astimezone(UTC):%Y-%m-%d %H:%M} UTC")
            if not _sleep_until(when, leader, names):
                return 1
            if _stopping():
                break
            if not _ping(leader):
                _lost(names, when)
                return 1
            for name in names:
                if _stopping():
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
    global _signum, _logged_signal
    _signum, _logged_signal = None, False
    previous = {s: signal.signal(s, _on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    raw = os.environ.get("WORKER_MODE")
    if raw is not None and raw not in ("trial", "live"):
        _log(f"WORKER_MODE={raw} is not 'trial' or 'live' — running in trial mode")
    try:
        return _loop(args.max_iter)
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


if __name__ == "__main__":
    sys.exit(main())
