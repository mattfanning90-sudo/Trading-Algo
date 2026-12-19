"""The worker's schedule: a tiny UTC cron matcher pinned to the old workflows."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from trading_algo.worker import schedule

UTC = timezone.utc
FIXTURES = Path(__file__).parent / "fixtures" / "workflows_2026-11-14"


def test_schedule_equals_the_workflows():  # AC5
    for job, wf in schedule.WORKFLOW_OF.items():
        text = (FIXTURES / wf).read_text()
        assert re.findall(r'cron:\s*"([^"]+)"', text) == [schedule.SCHEDULE[job]]


def test_daytrader_runs_23_times_on_a_weekday_and_never_at_23():
    mon = datetime(2026, 11, 16, tzinfo=UTC)
    expr = schedule.SCHEDULE["daytrader"]
    hits = [mon + timedelta(minutes=m) for m in range(1440)
            if schedule.matches(expr, mon + timedelta(minutes=m))]
    assert len(hits) == 23 and all(h.hour != 23 and h.minute == 7 for h in hits)
    sat = datetime(2026, 11, 14, tzinfo=UTC)
    assert not any(schedule.matches(expr, sat + timedelta(minutes=m)) for m in range(1440))


def test_next_fire_examples():
    assert schedule.next_fire("30 21 * * 1-5", datetime(2026, 11, 13, 21, 30, tzinfo=UTC)) == datetime(2026, 11, 16, 21, 30, tzinfo=UTC)
    assert schedule.next_fire("0 2 1 * *", datetime(2026, 11, 14, tzinfo=UTC)) == datetime(2026, 12, 1, 2, 0, tzinfo=UTC)


def test_next_fire_across_a_year_boundary():
    assert schedule.next_fire("0 2 1 * *", datetime(2026, 12, 1, 2, 0, tzinfo=UTC)) == datetime(2027, 1, 1, 2, 0, tzinfo=UTC)


def test_next_fire_converts_other_timezones_and_zeroes_seconds():
    aest = timezone(timedelta(hours=10))
    after = datetime(2026, 11, 14, 12, 0, 30, 5, tzinfo=aest)  # 02:00:30 UTC
    got = schedule.next_fire("5 2 * * *", after)
    assert got == datetime(2026, 11, 14, 2, 5, tzinfo=UTC)
    assert got.utcoffset() == timedelta(0) and got.second == 0 and got.microsecond == 0


def test_next_fire_is_strictly_after():
    t = datetime(2026, 11, 16, 21, 30, tzinfo=UTC)
    assert schedule.next_fire("* * * * *", t) == t + timedelta(minutes=1)
    assert schedule.next_fire("* * * * *", t + timedelta(seconds=10)) == t + timedelta(minutes=1)


def test_next_fire_raises_when_nothing_matches():
    with pytest.raises(ValueError):
        schedule.next_fire("0 0 30 2 *", datetime(2026, 11, 14, tzinfo=UTC))


def test_matches_converts_to_utc():
    aest = timezone(timedelta(hours=10))
    assert schedule.matches("30 21 * * *", datetime(2026, 11, 15, 7, 30, tzinfo=aest))


def test_lists_ranges_and_sunday_zero():
    sun = datetime(2026, 11, 15, 5, 0, tzinfo=UTC)
    assert schedule.matches("0 5 * * 0", sun)
    assert not schedule.matches("0 5 * * 1-5", sun)
    assert schedule.matches("0,30 5 * * 0,6", sun)


def test_dom_and_dow_both_restricted_use_the_or_rule():
    # 2026-11-16 is a Monday, not the 1st; 2026-12-01 is a Tuesday.
    assert schedule.matches("0 0 1 * 1", datetime(2026, 11, 16, tzinfo=UTC))
    assert schedule.matches("0 0 1 * 1", datetime(2026, 12, 1, tzinfo=UTC))
    assert not schedule.matches("0 0 1 * 1", datetime(2026, 11, 17, tzinfo=UTC))


@pytest.mark.parametrize("expr", [
    "*/5 * * * *", "0-30/5 * * * *",          # steps
    "0 0 * JAN *", "0 0 * * MON",              # names
    "* * * *", "* * * * * *", "",              # field count
    "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *",
    "* * * 0 *", "* * * 13 *", "* * * * 7", "* * * * 8",  # out of range (7 rejected)
    "5-1 * * * *", "a * * * *", ", * * * *", "1- * * * *",
])
def test_invalid_expressions_raise(expr):
    with pytest.raises(ValueError):
        schedule.matches(expr, datetime(2026, 11, 16, tzinfo=UTC))
    with pytest.raises(ValueError):
        schedule.next_fire(expr, datetime(2026, 11, 16, tzinfo=UTC))


def test_naive_datetime_is_rejected():
    with pytest.raises(ValueError):
        schedule.matches("* * * * *", datetime(2026, 11, 16))
    with pytest.raises(ValueError):
        schedule.next_fire("* * * * *", datetime(2026, 11, 16))


def test_catch_up_keys_and_values():
    assert set(schedule.CATCH_UP) == set(schedule.SCHEDULE)
    for job, window in schedule.CATCH_UP.items():
        assert window is None if job == "daytrader" else window == timedelta(hours=6)


def test_every_schedule_expression_parses():
    for expr in schedule.SCHEDULE.values():
        schedule.next_fire(expr, datetime(2026, 11, 14, tzinfo=UTC))
