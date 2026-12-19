"""The public website's screens (`python -m trading_algo.dashboard --site`): the
Midnight home screen at /, the book screens, the terminal at /classic.

Unlike the Mac app (`trading_algo.home`) there is no GitHub sync: books and
documents come straight from the store (Postgres when DATABASE_URL is set), and
job health from the worker's `job_runs`. The "new since you last looked" marker
is left out: on a shared site it would have to be per visitor (design 5.4).
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone

from .. import storage
from ..home.jobs import JobStatus, _hm
from . import home as home_api
from .book_service import BookService

# The three jobs the Mac home screen watched, with its labels. swarm,
# monthly_report and gitsync stay on the Runs page.
JOBS = {"equity": "Shares (daily)", "fx": "Currencies (daily)",
        "daytrader": "DAYTRADER (hourly)"}
SNAPSHOT = {"source": "site", "sha": None, "committed_at": None, "changed": False,
            "offline": False, "error": None}


def _utc(t: datetime) -> str:
    return _hm(t.astimezone(timezone.utc))


def job_status(health: dict) -> dict:
    """One `worker.history.job_health` row as the home screen's job dict, in plain
    English with times in UTC (as the Mac app wrote them)."""
    label = JOBS[health["job"]]
    slot, status, started = health["last_slot"], health["last_status"], health["last_started_at"]
    state = "running" if status == "running" else health["state"]
    if state == "running":
        text = f"{label} is running now"
    elif state == "failed":
        text = f"{label} failed at {_utc(started)}"
    elif state == "missed":
        text = f"{label} didn't run for its {_utc(slot)} slot"
    elif state == "late":
        text = f"{label} is late for its {_utc(slot)} slot"
    elif slot is None:                       # before the first recorded run
        text = f"{label}: no run recorded yet"
    elif status is None:                     # the slot is under 15 minutes old
        text = f"{label} is due for its {_utc(slot)} slot"
    else:
        text = f"{label} ran {_utc(started)}"
    last_run_at = started.astimezone(timezone.utc).isoformat() if started else None
    return asdict(JobStatus(health["job"], label, state, text, last_run_at, None))


def job_statuses(conn, now: datetime) -> list[dict]:
    from ..worker import history
    return [job_status(h) for h in history.job_health(conn, now, list(JOBS))]


def server_options(*, now=None) -> dict:
    """`create_server` / `serve` keyword arguments for the website. `now` is a
    clock (tests pin it). Live prices are always on; their download is shared
    between visitors by `price_cache` (15 minutes)."""
    clock = now or (lambda: datetime.now(timezone.utc))

    def build_home(sync_now: bool = False) -> dict:   # sync_now: no sync step here
        t = clock()
        jobs: list[dict] = []
        if storage.using_postgres():             # file mode (a local preview): no jobs
            from .. import pg_store
            jobs = job_statuses(pg_store.shared(), t)
        return home_api.build_home(jobs=jobs, seen_path=None, session_start=t.isoformat(),
                                   first_run=False, last_opened=None, now=t,
                                   snapshot=dict(SNAPSHOT))

    books = BookService(now=now, online=lambda: True)
    return {"home": build_home, "books": books, "site": True}
