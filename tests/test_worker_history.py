"""Run history: punctuality, the trial's day-trader count, job health, recent runs, CLI."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from trading_algo.worker import history

UTC = timezone.utc
MON = datetime(2026, 11, 16, tzinfo=UTC)


def _seed(conn, job, slot, delay_min=0.0, status="ok", verdict="pass", manual=False, log=""):
    conn.execute(
        "INSERT INTO job_runs (job, slot, started_at, finished_at, status, verdict, manual, log) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (job, slot, slot + timedelta(minutes=delay_min), slot + timedelta(minutes=delay_min + 1),
         status, verdict, manual, log))


@pytest.fixture
def conn(pg_backend):
    from trading_algo import pg_store
    return pg_store.shared()


def test_on_time_run_passes(conn):
    slot = MON.replace(hour=0, minute=7)
    _seed(conn, "daytrader", slot, 1.0)
    rows = history.punctuality(conn, MON)
    assert len(rows) == 1 and rows[0]["delay_minutes"] == 1.0 and rows[0]["manual"] is False
    assert history.trial_verdict(rows, {}) == []


def test_twelve_minutes_late_is_flagged(conn):
    slot = MON.replace(hour=21, minute=30)
    _seed(conn, "equity", slot, 12.0)
    out = history.trial_verdict(history.punctuality(conn, MON), {})
    assert len(out) == 1 and "equity" in out[0] and "2026-11-16 21:30" in out[0]


def test_ten_minutes_exactly_is_not_flagged():
    row = {"job": "fx", "slot": MON, "delay_minutes": 10.0, "manual": False}
    assert history.trial_verdict([row], {}) == []


def test_manual_runs_are_shown_but_not_judged_for_lateness(conn):
    _seed(conn, "fx", MON.replace(hour=5), 45.0, manual=True)
    rows = history.punctuality(conn, MON)
    assert rows[0]["manual"] is True and rows[0]["delay_minutes"] == 45.0
    assert history.trial_verdict(rows, {}) == []


def test_a_weekday_with_22_daytrader_runs_is_flagged(conn):
    for h in range(0, 22):
        _seed(conn, "daytrader", MON.replace(hour=h, minute=7))
    counts = history.daytrader_counts(conn, MON, now=MON + timedelta(days=1, hours=3))
    assert counts == {date(2026, 11, 16): 22}
    out = history.trial_verdict([], counts)
    assert len(out) == 1 and "2026-11-16" in out[0] and "22" in out[0]
    _seed(conn, "daytrader", MON.replace(hour=22, minute=7))
    counts = history.daytrader_counts(conn, MON, now=MON + timedelta(days=1, hours=3))
    assert counts == {date(2026, 11, 16): 23} and history.trial_verdict([], counts) == []


def test_daytrader_counts_skip_today_weekends_manual_and_count_zero_days(conn):
    fri, sat = datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 21, tzinfo=UTC)
    _seed(conn, "daytrader", sat.replace(hour=1, minute=7))             # weekend row: ignored
    _seed(conn, "daytrader", fri.replace(hour=1, minute=7), manual=True)  # manual: not counted
    now = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)                       # Tuesday, partial day
    counts = history.daytrader_counts(conn, MON, now=now)
    assert sorted(counts) == [date(2026, 11, 16) + timedelta(days=i) for i in (0, 1, 2, 3, 4, 7)]
    assert set(counts.values()) == {0}                                   # Tue 24th excluded


def test_no_run_two_hours_after_a_slot_is_missed(conn):
    slot = MON.replace(hour=21, minute=30)
    assert history.job_health(conn, slot + timedelta(minutes=14), ["equity"])[0]["state"] == "ok"
    assert history.job_health(conn, slot + timedelta(minutes=15), ["equity"])[0]["state"] == "late"
    assert history.job_health(conn, slot + timedelta(minutes=119), ["equity"])[0]["state"] == "late"
    h = history.job_health(conn, slot + timedelta(hours=2), ["equity"])[0]
    assert h == {"job": "equity", "state": "missed", "last_slot": slot, "last_status": None}


def test_job_health_ok_running_failed_abandoned(conn):
    slot = MON.replace(hour=21, minute=30)
    now = slot + timedelta(hours=3)
    for status, want in [("ok", "ok"), ("running", "ok"), ("failed", "failed"), ("abandoned", "failed")]:
        conn.execute("DELETE FROM job_runs")
        _seed(conn, "equity", slot, 0.5, status=status)
        h = history.job_health(conn, now, ["equity"])[0]
        assert (h["state"], h["last_status"], h["last_slot"]) == (want, status, slot)


def test_job_health_judges_the_latest_slot_not_older_ones(conn):
    _seed(conn, "equity", datetime(2026, 11, 13, 21, 30, tzinfo=UTC), status="failed")
    now = datetime(2026, 11, 16, 21, 40, tzinfo=UTC)   # Monday's slot is 10 min old, no run yet
    h = history.job_health(conn, now, ["equity"])[0]
    assert h["state"] == "ok" and h["last_slot"] == datetime(2026, 11, 16, 21, 30, tzinfo=UTC)


def test_job_health_monthly_job_finds_its_slot_weeks_back(conn):
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    h = history.job_health(conn, now, ["swarm"])[0]
    assert h["last_slot"] == datetime(2026, 11, 1, 2, tzinfo=UTC) and h["state"] == "missed"


def test_job_health_defaults_to_active_jobs_by_mode(conn, monkeypatch):
    now = datetime(2026, 11, 16, 12, tzinfo=UTC)
    monkeypatch.delenv("WORKER_MODE", raising=False)
    assert "gitsync" not in [h["job"] for h in history.job_health(conn, now)]
    monkeypatch.setenv("WORKER_MODE", "live")
    assert "gitsync" in [h["job"] for h in history.job_health(conn, now)]


def test_recent_runs_are_newest_first_and_capped(conn):
    for h in range(5):
        _seed(conn, "daytrader", MON.replace(hour=h, minute=7), 2.0, log="LOG")
    rows = history.recent_runs(conn, limit=3)
    assert [r["slot"].astimezone(UTC).hour for r in rows] == [4, 3, 2]
    assert "log" not in rows[0] and rows[0]["delay_minutes"] == 2.0
    assert set(rows[0]) == {"id", "job", "slot", "started_at", "finished_at", "delay_minutes",
                            "status", "verdict", "manual"}


def test_run_log_returns_one_runs_log(conn):
    _seed(conn, "fx", MON.replace(hour=23), log="hello")
    rid = history.recent_runs(conn, 1)[0]["id"]
    assert history.run_log(conn, rid) == "hello"
    assert history.run_log(conn, rid + 999) is None


def test_cli_exit_codes_and_output(pg_backend, conn, capsys, monkeypatch):
    monkeypatch.setattr(history, "_now", lambda: datetime(2026, 11, 17, 6, tzinfo=UTC))
    for h in range(23):
        _seed(conn, "daytrader", MON.replace(hour=h, minute=7), 1.0)
    assert history.main(["--since", "2026-11-16"]) == 0
    out = capsys.readouterr().out
    assert "TRIAL PASS" in out and "2026-11-16" in out and "Late by" in out
    _seed(conn, "equity", MON.replace(hour=21, minute=30), 30.0)
    assert history.main(["--since", "2026-11-16"]) == 1
    out = capsys.readouterr().out
    assert "TRIAL PASS" not in out and "equity" in out
