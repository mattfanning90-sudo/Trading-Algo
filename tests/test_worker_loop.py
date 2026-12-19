"""The worker loop: leadership, catch-up, one job at a time, honest restarts.

Time is faked (``loop._now`` / ``loop._sleep``) so nothing sleeps for real, and
``loop.run_job`` is faked so no real job ever runs."""
from __future__ import annotations

import os
import signal
import sys
import time
from urllib.parse import unquote
from datetime import UTC, datetime, timedelta

import pytest

from trading_algo import notifications
from trading_algo.worker import __main__ as loop
from trading_algo.worker.runner import RunResult

MON_2300 = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)
SAT_NOON = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)   # nothing is due or catchable on a Saturday
MON_2100 = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)


class Clock:
    """Fake time: ``sleep`` advances ``now``; ``on_sleep`` hooks let a test act mid-sleep."""

    def __init__(self, start, on_sleep=None):
        self.t, self.sleeps, self.on_sleep = start, [], on_sleep

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if self.on_sleep:
            self.on_sleep(len(self.sleeps), self)
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    def make(start, on_sleep=None, subset=True):
        c = Clock(start, on_sleep)
        if subset:   # hourly daytrader slots would interleave with the two jobs most tests are about
            monkeypatch.setattr(loop, "SCHEDULE", {k: loop.SCHEDULE[k] for k in ("equity", "fx")})
        monkeypatch.setattr(loop, "_now", c.now)
        monkeypatch.setattr(loop, "_sleep", c.sleep)
        return c
    return make


@pytest.fixture
def calls(monkeypatch):
    got = []

    def fake(job, slot, **kw):
        got.append((job.name, slot, kw))
        return RunResult("ok", "pass", "")
    monkeypatch.setattr(loop, "run_job", fake)
    return got


@pytest.fixture
def sent(monkeypatch):
    got = []
    monkeypatch.setattr(notifications, "notify",
                        lambda event, message, level="info", channel=None, **f:
                        got.append({"event": event, "message": message, "level": level}))
    return got


# --- pure functions -------------------------------------------------------

def test_catchup_runs_a_missed_daily_job_within_6h():
    assert ("equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC)) in loop.due_catchups(
        MON_2300, {"equity": datetime(2026, 11, 13, 21, 30, tzinfo=UTC)}, ["equity"])


def test_no_catchup_after_6h():
    assert loop.due_catchups(datetime(2026, 11, 17, 4, 0, tzinfo=UTC), {"equity": None}, ["equity"]) == []


def test_no_catchup_for_the_day_trader():
    assert loop.due_catchups(datetime(2026, 11, 16, 10, 30, tzinfo=UTC), {"daytrader": None}, ["daytrader"]) == []


def test_no_catchup_when_the_slot_is_already_recorded():
    slot = datetime(2026, 11, 16, 21, 30, tzinfo=UTC)
    assert loop.due_catchups(MON_2300, {"equity": slot}, ["equity"]) == []


def test_no_catchup_when_a_later_manual_run_exists():
    later = datetime(2026, 11, 16, 22, 10, tzinfo=UTC)
    assert loop.due_catchups(MON_2300, {"equity": later}, ["equity"]) == []


def test_trial_mode_never_schedules_gitsync(monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    assert "gitsync" not in loop.active_jobs()


def test_live_mode_schedules_gitsync(monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "live")
    assert loop.active_jobs() == list(loop.SCHEDULE)


def test_anything_but_live_is_trial(monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "LIVE ")
    assert loop.mode() == "LIVE " and "gitsync" not in loop.active_jobs()


def test_next_due_is_the_soonest_fire():
    when, names = loop.next_due(MON_2100, ["equity", "fx"])
    assert (when, names) == (datetime(2026, 11, 16, 21, 30, tzinfo=UTC), ["equity"])


def test_same_minute_jobs_come_back_in_schedule_order(monkeypatch):
    monkeypatch.setattr(loop, "SCHEDULE", {"b": "0 5 * * *", "a": "0 5 * * *", "c": "1 5 * * *"})
    when, names = loop.next_due(MON_2100, ["a", "c", "b"])
    assert names == ["b", "a"] and when == datetime(2026, 11, 17, 5, 0, tzinfo=UTC)


# --- startup: abandoned rows, leadership, DB down -------------------------

def test_startup_marks_running_rows_abandoned_and_alerts(pg_backend, clock, calls, sent):
    from trading_algo import pg_store
    slot = datetime(2026, 11, 16, 21, 30, tzinfo=UTC)
    pg_store.claim_run(pg_store.shared(), "equity", slot, False)   # left 'running' by a killed worker
    clock(MON_2300)   # equity would otherwise be caught up: its slot is within 6 h
    assert loop.main(["--max-iter", "0"]) == 0
    row = pg_store.shared().execute("SELECT status FROM job_runs WHERE job='equity'").fetchone()
    assert row[0] == "abandoned"
    assert [s["event"] for s in sent] == ["worker_job_interrupted"]
    assert sent[0]["level"] == "error"
    assert sent[0]["message"] == (
        "equity at 2026-11-16 21:30 UTC was cut off by a restart. It was not re-run; run it by hand "
        "if needed: railway ssh --service worker -- python -m trading_algo.worker run equity")
    assert not [c for c in calls if c[0] == "equity" and c[1] == slot]   # NOT re-run
    assert loop.last_slots(pg_store.shared())["equity"] == slot          # abandoned counts as done


def test_second_worker_waits_for_leadership(pg_backend, clock, calls, sent):
    from trading_algo import pg_store
    first = pg_store.connect()
    assert pg_store.try_leader(first)
    logs = []

    def release(n, c):
        logs.append(n)
        if n == 2:
            first.close()   # worker A goes away
    c = clock(SAT_NOON, release)
    assert loop.main(["--max-iter", "0"]) == 0
    assert c.sleeps[:2] == [30, 30] and len(c.sleeps) == 2   # B waited, then took over


def test_waiting_for_the_previous_worker_is_logged(pg_backend, clock, calls, sent, capsys):
    from trading_algo import pg_store
    first = pg_store.connect()
    pg_store.try_leader(first)
    try:
        clock(SAT_NOON, lambda n, c: first.close())
        loop.main(["--max-iter", "0"])
    finally:
        first.close()
    assert "waiting for the previous worker to stop" in capsys.readouterr().out


def test_database_down_at_startup_retries_with_backoff(pg_backend, clock, calls, sent, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    real, fails = pg_store.connect, [0]

    def flaky(url=None):
        if fails[0] < 4:
            fails[0] += 1
            raise psycopg.OperationalError("connection refused")
        return real(url)
    monkeypatch.setattr(pg_store, "connect", flaky)
    c = clock(SAT_NOON)
    assert loop.main(["--max-iter", "0"]) == 0
    assert c.sleeps == [5, 10, 20, 40]


def test_backoff_is_capped_at_60s(pg_backend, clock, calls, sent, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    real, fails = pg_store.connect, [0]

    def flaky(url=None):
        if fails[0] < 7:
            fails[0] += 1
            raise psycopg.OperationalError("down")
        return real(url)
    monkeypatch.setattr(pg_store, "connect", flaky)
    c = clock(SAT_NOON)
    loop.main(["--max-iter", "0"])
    assert c.sleeps == [5, 10, 20, 40, 60, 60, 60]


def test_leader_connection_has_tcp_keepalives(pg_backend, clock, calls, sent, monkeypatch):
    from trading_algo import pg_store
    urls = []
    real = pg_store.connect
    monkeypatch.setattr(pg_store, "connect", lambda url=None: (urls.append(url), real(url))[1])
    clock(SAT_NOON)
    loop.main(["--max-iter", "0"])
    assert urls and all("keepalives=1" in u and "keepalives_idle=30" in u and "keepalives_interval=10" in u
                        and "keepalives_count=3" in u and "tcp_keepalives_idle=30" in unquote(u) for u in urls)


# --- the loop proper ------------------------------------------------------

def test_loop_runs_due_job_with_its_slot_and_never_the_shared_connection(pg_backend, clock, calls, sent):
    clock(MON_2100)
    assert loop.main(["--max-iter", "1"]) == 0
    name, slot, kw = calls[0]
    assert (name, slot) == ("equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC))
    assert not kw.get("conn") and not kw.get("manual")


def test_sleep_is_in_chunks_of_at_most_60s(pg_backend, clock, calls, sent):
    c = clock(MON_2100)
    loop.main(["--max-iter", "1"])
    assert max(c.sleeps) <= 60 and len(c.sleeps) == 30


def test_loop_survives_a_crashing_job(pg_backend, clock, monkeypatch, sent, capsys):
    ran = []

    def fake(job, slot, **kw):
        ran.append(job.name)
        if len(ran) == 1:
            raise RuntimeError("boom")
        return RunResult("ok", None, "")
    monkeypatch.setattr(loop, "run_job", fake)
    clock(MON_2100)
    assert loop.main(["--max-iter", "2"]) == 0
    assert ran == ["equity", "fx"]
    assert "boom" in capsys.readouterr().out


def test_a_slot_that_passed_during_a_long_job_is_run_late_with_its_own_slot(pg_backend, clock, monkeypatch, sent):
    ran = []
    c = clock(MON_2100)

    def fake(job, slot, **kw):
        ran.append((job.name, slot))
        if job.name == "equity":
            c.t += timedelta(hours=2, minutes=40)   # equity takes until 00:10
        return RunResult("ok", None, "")
    monkeypatch.setattr(loop, "run_job", fake)
    loop.main(["--max-iter", "2"])
    assert ran == [("equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC)),
                   ("fx", datetime(2026, 11, 16, 23, 0, tzinfo=UTC))]


def test_startup_catchup_runs_a_missed_job(pg_backend, clock, calls, sent):
    clock(MON_2300)
    loop.main(["--max-iter", "0"])
    assert ("equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC)) in [(n, s) for n, s, _ in calls]


def test_lost_leader_connection_is_found_within_a_minute_alerts_and_exits_nonzero(
        pg_backend, clock, calls, sent, monkeypatch, capsys):
    from trading_algo import pg_store
    held = []
    real = pg_store.connect
    monkeypatch.setattr(pg_store, "connect", lambda url=None: held.append(real(url)) or held[-1])

    def kill_leader(n, c):
        if n == 1:
            admin = real()
            admin.execute("SELECT pg_terminate_backend(%s)", (held[0].pgconn.backend_pid,))
            admin.close()
    c = clock(MON_2100, kill_leader)
    assert loop.main(["--max-iter", "1"]) == 1
    assert calls == []
    assert c.t < datetime(2026, 11, 16, 21, 30, tzinfo=UTC)   # found out BEFORE the slot, not at it
    assert [e["event"] for e in sent] == ["worker_db_unreachable"]
    assert sent[0]["level"] == "error" and "equity" in sent[0]["message"]
    assert ("lost the database connection that holds the scheduler lock — exiting so Railway "
            "restarts the worker") in capsys.readouterr().out


# --- signals --------------------------------------------------------------

def test_sigterm_between_jobs_exits_zero_promptly(pg_backend, clock, calls, sent):
    c = clock(MON_2100, lambda n, c: os.kill(os.getpid(), signal.SIGTERM) if n == 2 else None)
    assert loop.main([]) == 0   # no --max-iter: only the signal ends this
    assert calls == [] and len(c.sleeps) == 2


def test_sigterm_during_a_job_lets_it_finish_then_exits_zero(pg_backend, clock, monkeypatch, sent):
    ran = []

    def fake(job, slot, **kw):
        ran.append(job.name)
        os.kill(os.getpid(), signal.SIGTERM)   # arrives mid-job
        return RunResult("ok", None, "")
    monkeypatch.setattr(loop, "run_job", fake)
    clock(MON_2100)
    assert loop.main([]) == 0
    assert ran == ["equity"]   # finished; the next job (fx) never started


def test_sigterm_handler_is_restored_after_main(pg_backend, clock, calls, sent):
    before = signal.getsignal(signal.SIGTERM)
    clock(SAT_NOON)
    loop.main(["--max-iter", "0"])
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_loop_logs_leadership_and_what_is_next(pg_backend, clock, calls, sent, capsys, monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    clock(MON_2100)
    loop.main(["--max-iter", "1"])
    out = capsys.readouterr().out
    assert "[worker] leader acquired; mode=trial; jobs=equity,fx\n" in out
    assert "[worker] next: equity at 2026-11-16 21:30 UTC\n" in out
    assert "is not 'trial' or 'live'" not in out


def test_an_unrecognised_worker_mode_is_warned_about_once(pg_backend, clock, calls, sent, capsys, monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "Live")
    clock(SAT_NOON)
    loop.main(["--max-iter", "0"])
    out = capsys.readouterr().out
    assert out.count("WORKER_MODE=Live is not 'trial' or 'live' \u2014 running in trial mode") == 1


def test_valid_worker_modes_are_not_warned_about(pg_backend, clock, calls, sent, capsys, monkeypatch):
    for value in ("trial", "live"):
        monkeypatch.setenv("WORKER_MODE", value)
        clock(SAT_NOON)
        loop.main(["--max-iter", "0"])
    assert "is not 'trial' or 'live'" not in capsys.readouterr().out


# --- manual run -----------------------------------------------------------

def test_manual_run_uses_the_current_minute_and_manual_flag(pg_backend, clock, monkeypatch, capsys):
    got = []
    monkeypatch.setattr(loop, "run_job", lambda job, slot, **kw: got.append((job.name, slot, kw)) or RunResult("ok", "pass", "x"))
    clock(datetime(2026, 11, 16, 10, 5, 42, tzinfo=UTC))
    assert loop.main(["run", "fx"]) == 0
    assert got == [("fx", datetime(2026, 11, 16, 10, 5, tzinfo=UTC), {"manual": True})]
    assert "ok" in capsys.readouterr().out


def test_manual_run_exit_1_on_failure(monkeypatch, clock):
    monkeypatch.setattr(loop, "run_job", lambda job, slot, **kw: RunResult("failed", "error", ""))
    clock(SAT_NOON)
    assert loop.main(["run", "equity"]) == 1


def test_manual_run_exit_1_when_the_minute_was_already_claimed(monkeypatch, clock):
    monkeypatch.setattr(loop, "run_job", lambda job, slot, **kw: None)
    clock(SAT_NOON)
    assert loop.main(["run", "equity"]) == 1


def test_manual_run_refuses_unknown_job(capsys):
    assert loop.main(["run", "nope"]) == 1
    assert "unknown job" in capsys.readouterr().err


def test_manual_run_refuses_gitsync_in_trial(monkeypatch, capsys):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    monkeypatch.setattr(loop, "run_job", lambda *a, **k: pytest.fail("must not run"))
    assert loop.main(["run", "gitsync"]) == 1
    assert "trial" in capsys.readouterr().err


# --- fix round 1 ----------------------------------------------------------

def test_dead_lock_connection_at_the_batch_alerts_naming_the_due_jobs(pg_backend, clock, calls, sent, monkeypatch):
    from trading_algo import pg_store
    held, real = [], pg_store.connect
    monkeypatch.setattr(pg_store, "connect", lambda url=None: held.append(real(url)) or held[-1])

    def kill_last_chunk(n, c):
        if n == 30:   # the very last minute before 21:30
            admin = real()
            admin.execute("SELECT pg_terminate_backend(%s)", (held[0].pgconn.backend_pid,))
            admin.close()
    clock(MON_2100, kill_last_chunk)
    assert loop.main(["--max-iter", "1"]) == 1
    assert calls == [] and [e["event"] for e in sent] == ["worker_db_unreachable"]
    assert "equity" in sent[0]["message"] and "21:30" in sent[0]["message"]


def test_startup_outage_alerts_once_after_5_minutes(pg_backend, clock, calls, sent, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    real, fails = pg_store.connect, [0]

    def flaky(url=None):
        if fails[0] < 9:   # failures at t = 0,5,15,35,75,135,195,255,315 s
            fails[0] += 1
            raise psycopg.OperationalError("down")
        return real(url)
    monkeypatch.setattr(pg_store, "connect", flaky)
    clock(SAT_NOON)
    loop.main(["--max-iter", "0"])
    assert [e["event"] for e in sent] == ["worker_db_unreachable"]   # exactly one for the whole outage
    assert sent[0]["level"] == "error"


def test_startup_outage_alerts_once_when_a_scheduled_slot_passes_first(pg_backend, clock, calls, sent, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    real, fails = pg_store.connect, [0]

    def flaky(url=None):
        if fails[0] < 8:   # failures up to t = 255 s: under 5 minutes, but 21:30 passes at 120 s
            fails[0] += 1
            raise psycopg.OperationalError("down")
        return real(url)
    monkeypatch.setattr(pg_store, "connect", flaky)
    clock(datetime(2026, 11, 16, 21, 28, tzinfo=UTC))
    loop.main(["--max-iter", "0"])
    assert [e["event"] for e in sent] == ["worker_db_unreachable"]
    assert "equity" in sent[0]["message"]


def test_short_startup_blip_sends_no_alert(pg_backend, clock, calls, sent, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from trading_algo import pg_store
    real, fails = pg_store.connect, [0]

    def flaky(url=None):
        if fails[0] < 2:
            fails[0] += 1
            raise psycopg.OperationalError("down")
        return real(url)
    monkeypatch.setattr(pg_store, "connect", flaky)
    clock(SAT_NOON)
    loop.main(["--max-iter", "0"])
    assert sent == []


def test_signal_handler_only_sets_a_flag_even_if_stdout_is_mid_write(monkeypatch):
    class Reentrant:
        def write(self, s):
            raise RuntimeError("reentrant call")
        flush = write
    monkeypatch.setattr(loop, "_signum", None)
    monkeypatch.setattr(sys, "stdout", Reentrant())
    loop._on_signal(signal.SIGTERM, None)   # must not raise, must not print
    assert loop._signum == signal.SIGTERM


def test_signal_is_logged_by_the_loop_not_the_handler(pg_backend, clock, calls, sent, capsys):
    clock(MON_2100, lambda n, c: loop._on_signal(signal.SIGTERM, None) if n == 1 else None)
    assert loop.main([]) == 0
    assert "received SIGTERM" in capsys.readouterr().out


def test_production_sleep_really_waits_and_wakes_on_a_signal(monkeypatch):
    monkeypatch.setattr(loop, "_signum", None)
    t = time.monotonic()
    loop._sleep(0.2)
    assert 0.19 <= time.monotonic() - t < 1.5
    monkeypatch.setattr(loop, "_signum", signal.SIGTERM)
    t = time.monotonic()
    loop._sleep(30)
    assert time.monotonic() - t < 1.5


def test_a_slot_two_hours_late_is_skipped_with_one_warning(pg_backend, clock, monkeypatch, sent):
    ran = []
    c = clock(MON_2100 + timedelta(minutes=25), subset=False)   # 21:25

    def fake(job, slot, **kw):
        ran.append((job.name, slot))
        if job.name == "equity":
            c.t += timedelta(hours=3)   # equity overruns: now 00:30 Tue
        return RunResult("ok", None, "")
    monkeypatch.setattr(loop, "run_job", fake)
    loop.main(["--max-iter", "4"])   # batches: 21:30, 22:07, 23:00, 00:07
    assert ("daytrader", datetime(2026, 11, 16, 22, 7, tzinfo=UTC)) not in ran
    skipped = [e for e in sent if e["event"] == "worker_job_skipped"]
    assert len(skipped) == 1 and all(e["level"] == "warning" for e in skipped)
    assert "22:07" in skipped[0]["message"] and "daytrader" in skipped[0]["message"]
    assert ("fx", datetime(2026, 11, 16, 23, 0, tzinfo=UTC)) in ran      # 6 h window: still runs, late
    assert ("daytrader", datetime(2026, 11, 17, 0, 7, tzinfo=UTC)) in ran  # 23 min late: runs, original slot


def test_run_skips_beyond_the_window_and_runs_within_it(clock, calls, sent):
    slot = datetime(2026, 11, 16, 22, 7, tzinfo=UTC)
    clock(slot + timedelta(minutes=20), subset=False)
    loop._run("daytrader", slot)
    assert [(n, s) for n, s, _ in calls] == [("daytrader", slot)] and sent == []
    clock(slot + timedelta(minutes=51), subset=False)
    loop._run("daytrader", slot)
    assert len(calls) == 1 and [e["event"] for e in sent] == ["worker_job_skipped"]


def test_leader_connection_asks_the_server_for_keepalives_too(pg_backend):
    from trading_algo import pg_store
    c = pg_store.connect(loop._leader_url())
    try:
        assert c.execute("SHOW tcp_keepalives_idle").fetchone()[0] == "30"
        assert c.execute("SHOW tcp_keepalives_interval").fetchone()[0] == "10"
        assert c.execute("SHOW tcp_keepalives_count").fetchone()[0] == "3"
        assert "t_" in c.execute("SHOW search_path").fetchone()[0]   # the URL's own options survive
    finally:
        c.close()


def test_leader_url_merges_with_existing_options_and_dsn_form(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@h/db?options=-csearch_path%3Dx&sslmode=require")
    u = unquote(loop._leader_url())
    assert "-csearch_path=x -c tcp_keepalives_idle=30" in u and "sslmode=require" in u
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@h/db")
    assert "tcp_keepalives_count=3" in unquote(loop._leader_url())


def test_startup_catchups_run_in_slot_order():
    last = {"equity": None, "fx": None}
    got = loop.due_catchups(datetime(2026, 11, 16, 23, 5, tzinfo=UTC), last, ["equity", "fx"])
    assert [n for n, _ in got] == ["equity", "fx"] and got[0][1] < got[1][1]
    got = loop.due_catchups(datetime(2026, 11, 16, 23, 5, tzinfo=UTC), last, ["fx", "equity"])
    assert [n for n, _ in got] == ["equity", "fx"]


def test_a_dead_connection_before_a_catchup_exits_nonzero(pg_backend, clock, calls, sent, monkeypatch):
    monkeypatch.setattr(loop, "_ping", lambda leader: False)
    clock(MON_2300)
    assert loop.main(["--max-iter", "0"]) == 1
    assert calls == [] and [e["event"] for e in sent] == ["worker_db_unreachable"]


def test_a_missing_database_url_exits_nonzero_with_a_plain_message(monkeypatch, clock, calls, sent, capsys):
    pytest.importorskip("psycopg")   # the real loop needs it to even try
    monkeypatch.delenv("DATABASE_URL", raising=False)
    c = clock(SAT_NOON)
    assert loop.main(["--max-iter", "0"]) == 1
    assert c.sleeps == [] and "DATABASE_URL" in capsys.readouterr().out


def test_a_non_connection_error_is_not_retried(pg_backend, clock, calls, sent, monkeypatch, capsys):
    from trading_algo import pg_store

    def bad(url=None):
        raise PermissionError("no")
    monkeypatch.setattr(pg_store, "connect", bad)
    c = clock(SAT_NOON)
    assert loop.main(["--max-iter", "0"]) == 1
    assert c.sleeps == []


def test_a_waiting_worker_leaves_running_rows_alone(pg_backend, clock, calls, sent):
    from trading_algo import pg_store
    first = pg_store.connect()
    assert pg_store.try_leader(first)
    pg_store.claim_run(pg_store.shared(), "equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC), False)
    clock(MON_2300, lambda n, c: loop._on_signal(signal.SIGTERM, None))
    try:
        assert loop.main([]) == 0   # stopped while still waiting
    finally:
        first.close()
    assert pg_store.shared().execute("SELECT status FROM job_runs").fetchone()[0] == "running"
    assert sent == [] and calls == []


def test_real_schedule_trial_mode_never_runs_gitsync(pg_backend, clock, calls, sent, monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    clock(datetime(2026, 11, 16, 23, 30, tzinfo=UTC), subset=False)
    loop.main(["--max-iter", "2"])
    assert calls and "gitsync" not in [n for n, _, _ in calls]


def test_real_schedule_live_mode_runs_gitsync(pg_backend, clock, calls, sent, monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "live")
    clock(datetime(2026, 11, 16, 23, 30, tzinfo=UTC), subset=False)
    loop.main(["--max-iter", "1"])
    assert "gitsync" in [n for n, _, _ in calls]
