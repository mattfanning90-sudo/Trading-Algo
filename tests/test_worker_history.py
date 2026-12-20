"""Run history: punctuality, the trial's day-trader count, job health, recent runs, CLI."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from trading_algo.worker import history

UTC = timezone.utc
MON = datetime(2026, 11, 16, tzinfo=UTC)
GOOD = {date(2026, 11, 16) + timedelta(days=i): 23 for i in range(3)}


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
    assert history.trial_verdict(rows, GOOD) == []


def test_twelve_minutes_late_is_flagged(conn):
    slot = MON.replace(hour=21, minute=30)
    _seed(conn, "equity", slot, 12.0)
    out = history.trial_verdict(history.punctuality(conn, MON), GOOD)
    assert len(out) == 1 and "equity" in out[0] and "2026-11-16 21:30" in out[0]


def test_ten_minutes_exactly_is_not_flagged():
    row = {"job": "fx", "slot": MON, "delay_minutes": 10.0, "manual": False}
    assert history.trial_verdict([row], GOOD) == []


def test_manual_runs_are_shown_but_not_judged_for_lateness(conn):
    _seed(conn, "fx", MON.replace(hour=5), 45.0, manual=True)
    rows = history.punctuality(conn, MON)
    assert rows[0]["manual"] is True and rows[0]["delay_minutes"] == 45.0
    assert history.trial_verdict(rows, GOOD) == []


def test_a_weekday_with_22_daytrader_runs_is_flagged(conn):
    for h in range(0, 22):
        _seed(conn, "daytrader", MON.replace(hour=h, minute=7))
    counts = history.daytrader_counts(conn, MON, now=MON + timedelta(days=1, hours=3))
    assert counts == {date(2026, 11, 16): 22}
    out = history.trial_verdict([], {**GOOD, **counts})
    assert len(out) == 1 and "2026-11-16" in out[0] and "22" in out[0]
    _seed(conn, "daytrader", MON.replace(hour=22, minute=7))
    counts = history.daytrader_counts(conn, MON, now=MON + timedelta(days=1, hours=3))
    assert counts == {date(2026, 11, 16): 23} and history.trial_verdict([], GOOD) == []


def test_daytrader_counts_skip_today_weekends_manual_and_count_zero_days(conn):
    fri, sat = datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 21, tzinfo=UTC)
    _seed(conn, "daytrader", sat.replace(hour=1, minute=7))             # weekend row: ignored
    _seed(conn, "daytrader", fri.replace(hour=1, minute=7), manual=True)  # manual: not counted
    now = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)                       # Tuesday, partial day
    counts = history.daytrader_counts(conn, MON, now=now)
    assert sorted(counts) == [date(2026, 11, 16) + timedelta(days=i) for i in (0, 1, 2, 3, 4, 7)]
    assert set(counts.values()) == {0}                                   # Tue 24th excluded


def test_no_run_two_hours_after_a_slot_is_missed(conn):
    _seed(conn, "daytrader", MON.replace(hour=0, minute=7))    # history began earlier that day
    slot = MON.replace(hour=21, minute=30)
    assert history.job_health(conn, slot + timedelta(minutes=14), ["equity"])[0]["state"] == "ok"
    assert history.job_health(conn, slot + timedelta(minutes=15), ["equity"])[0]["state"] == "late"
    assert history.job_health(conn, slot + timedelta(minutes=119), ["equity"])[0]["state"] == "late"
    h = history.job_health(conn, slot + timedelta(hours=2), ["equity"])[0]
    assert h == {"job": "equity", "state": "missed", "last_slot": slot, "last_status": None,
                 "last_started_at": None}


def test_job_health_judges_nothing_before_any_run_is_recorded(conn):
    now = MON.replace(hour=21, minute=30) + timedelta(hours=5)      # long past every slot
    for h in history.job_health(conn, now, ["equity", "fx", "daytrader"]):
        assert (h["state"], h["last_slot"], h["last_status"]) == ("ok", None, None), h


def test_job_health_does_not_judge_a_slot_before_the_first_recorded_run(conn):
    _seed(conn, "daytrader", MON.replace(hour=22, minute=7))        # the first row of all
    now = MON.replace(hour=23) + timedelta(hours=2, minutes=30)     # Tue 01:30
    by_job = {h["job"]: h for h in history.job_health(conn, now, ["equity", "fx"])}
    assert (by_job["equity"]["state"], by_job["equity"]["last_slot"]) == ("ok", None)  # 21:30 < 22:07
    assert by_job["fx"]["state"] == "missed"                        # 23:00 is after it: judged
    assert by_job["fx"]["last_slot"] == MON.replace(hour=23)


def test_job_health_carries_the_runs_start_time(conn):
    slot = MON.replace(hour=21, minute=30)
    _seed(conn, "equity", slot, 1.0)
    h = history.job_health(conn, slot + timedelta(hours=1), ["equity"])[0]
    assert h["last_started_at"] == slot + timedelta(minutes=1)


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
    _seed(conn, "daytrader", datetime(2026, 10, 30, 0, 7, tzinfo=UTC))   # history began before it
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


def test_monthly_reports_stay_listed_after_daily_runs_push_them_out(conn):
    """About 26 runs a weekday, so the newest 200 cover little more than a week
    and a monthly report would drop off the Runs page long before the next one."""
    _seed(conn, "monthly_report", datetime(2026, 11, 1, 3, tzinfo=UTC))
    for h in range(5):
        _seed(conn, "daytrader", MON.replace(hour=h, minute=7))
    rows = history.recent_runs(conn, limit=3)
    assert [r["job"] for r in rows] == ["daytrader"] * 3 + ["monthly_report"]


def test_run_log_returns_one_runs_log(conn):
    _seed(conn, "fx", MON.replace(hour=23), log="hello")
    rid = history.recent_runs(conn, 1)[0]["id"]
    assert history.run_log(conn, rid) == "hello"
    assert history.run_log(conn, rid + 999) is None


def _good_week(conn, days=(16, 17, 18, 19)):
    for d in days:
        day = datetime(2026, 11, d, tzinfo=UTC)
        for h in range(23):
            _seed(conn, "daytrader", day.replace(hour=h, minute=7), 1.0)
        _seed(conn, "equity", day.replace(hour=21, minute=30), 1.0)
        _seed(conn, "fx", day.replace(hour=23), 1.0)


FRI = datetime(2026, 11, 20, 6, tzinfo=UTC)


def test_cli_exit_codes_and_output(pg_backend, conn, capsys, monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    monkeypatch.setattr(history, "_now", lambda: FRI)
    _good_week(conn)
    assert history.main(["--since", "2026-11-16"]) == 0
    out = capsys.readouterr().out
    assert "TRIAL PASS" in out and "2026-11-16" in out and "Late by" in out
    _seed(conn, "equity", datetime(2026, 11, 13, 21, 30, tzinfo=UTC), 30.0)
    assert history.main(["--since", "2026-11-13"]) == 1
    out = capsys.readouterr().out
    assert "TRIAL PASS" not in out and "equity" in out


def test_empty_or_short_window_fails(conn, pg_backend, capsys, monkeypatch):
    monkeypatch.setattr(history, "_now", lambda: FRI)
    assert history.main(["--since", "2026-11-20"]) == 1          # no complete weekday
    assert "needs 3" in capsys.readouterr().out
    assert history.main(["--since", "2026-11-14"]) == 1          # Saturday start: weekdays 16-19 but empty
    out = history.trial_verdict([], {date(2026, 11, 16): 23})
    assert out == ["only 1 complete weekday(s) in the window (the trial needs 3)"]
    assert history.trial_verdict([], {}) [0].startswith("only 0")


def test_never_started_daily_slot_fails(conn, pg_backend, capsys, monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    _good_week(conn, days=(16, 17, 18, 19))
    conn.execute("DELETE FROM job_runs WHERE job = 'equity' AND slot = %s",
                 (datetime(2026, 11, 17, 21, 30, tzinfo=UTC),))
    miss = history.missing_slots(conn, MON, FRI)
    assert miss == ["equity slot 2026-11-17 21:30 UTC never started"]
    assert history.missing_slots(conn, MON, FRI, ["fx"]) == []
    # the last 10 minutes before `now` are not yet judged
    assert history.missing_slots(conn, MON, datetime(2026, 11, 17, 21, 39, tzinfo=UTC), ["equity"]) == []
    monkeypatch.setattr(history, "_now", lambda: FRI)
    assert history.main(["--since", "2026-11-16"]) == 1
    assert "never started" in capsys.readouterr().out


def test_manual_run_does_not_fill_a_scheduled_slot(conn):
    _seed(conn, "equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC), manual=True)
    assert "equity slot 2026-11-16 21:30 UTC never started" in history.missing_slots(
        conn, MON, FRI, ["equity"])


@pytest.mark.parametrize("status", ["failed", "abandoned"])
def test_failed_scheduled_run_fails_the_trial(conn, status):
    _seed(conn, "equity", MON.replace(hour=21, minute=30), status=status, verdict="error")
    out = history.trial_verdict(history.punctuality(conn, MON), GOOD)
    assert out == [f"equity 2026-11-16 21:30 UTC {status}"]


def test_ten_minutes_two_seconds_fails(conn):
    slot = MON.replace(hour=21, minute=30)
    conn.execute(
        "INSERT INTO job_runs (job, slot, started_at, status) VALUES ('equity', %s, %s, 'ok')",
        (slot, slot + timedelta(minutes=10, seconds=2)))
    rows = history.punctuality(conn, MON)
    assert rows[0]["delay_minutes"] == 10.0
    assert len(history.trial_verdict(rows, GOOD)) == 1


def test_results_do_not_depend_on_the_session_timezone(conn, pg_backend, capsys, monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    monkeypatch.setattr(history, "_now", lambda: FRI)
    _good_week(conn)
    # a run at 23:07 UTC-adjacent edge: Kiritimati (+14) would shift ::date by a day
    base = history.daytrader_counts(conn, MON, now=FRI)
    assert history.main(["--since", "2026-11-16"]) == 0
    out_utc = capsys.readouterr().out
    conn.execute("SET TimeZone = 'Pacific/Kiritimati'")
    assert history.daytrader_counts(conn, MON, now=FRI) == base
    assert history.main(["--since", "2026-11-16"]) == 0
    assert capsys.readouterr().out == out_utc


def test_cli_without_database_url_says_so_and_exits_2(monkeypatch, capsys):
    from trading_algo import pg_store
    monkeypatch.delenv("DATABASE_URL", raising=False)
    pg_store.reset_shared()
    assert history.main(["--since", "2026-11-16"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err
