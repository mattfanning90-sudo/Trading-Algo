"""Market calendar helpers (timezone-aware)."""
from datetime import datetime
from zoneinfo import ZoneInfo

from trading_algo import calendars
from trading_algo.regions import get_region

SYD = ZoneInfo("Australia/Sydney")
ASX = get_region("ASX")


def test_open_during_session():
    # Wed 2024-01-10, 12:00 Sydney -> open (10:00-16:00)
    dt = datetime(2024, 1, 10, 12, 0, tzinfo=SYD)
    assert calendars.is_market_open(ASX, dt) is True


def test_closed_on_weekend():
    sat = datetime(2024, 1, 13, 12, 0, tzinfo=SYD)
    assert calendars.is_market_open(ASX, sat) is False


def test_after_close():
    dt = datetime(2024, 1, 10, 17, 0, tzinfo=SYD)
    assert calendars.is_market_open(ASX, dt) is False
    assert calendars.is_after_close(ASX, dt) is True


def test_before_open_not_after_close():
    dt = datetime(2024, 1, 10, 9, 0, tzinfo=SYD)
    assert calendars.is_after_close(ASX, dt) is False


def test_next_close_is_future_weekday():
    dt = datetime(2024, 1, 10, 17, 0, tzinfo=SYD)   # after Wed close
    nxt = calendars.next_close(ASX, dt)
    assert nxt > dt
    assert nxt.weekday() < 5
    assert (nxt.hour, nxt.minute) == (ASX.market_close.hour, ASX.market_close.minute)


def test_a_session_is_finished_only_after_its_close_has_settled():
    """The worker makes up a late evening run until 03:30 UTC, by when Sydney
    is trading again: that day's price is not a close yet."""
    from datetime import date
    syd = ZoneInfo("Australia/Sydney")
    day = date(2026, 12, 21)                                       # a Monday
    at = lambda h, m: datetime(2026, 12, 21, h, m, tzinfo=syd)     # noqa: E731
    assert calendars.session_finished(ASX, day, at(13, 0)) is False
    assert calendars.session_finished(ASX, day, at(16, 5)) is False    # closing auction
    assert calendars.session_finished(ASX, day, at(16, 15)) is True
    assert calendars.session_finished(ASX, date(2026, 12, 18), at(13, 0)) is True


def test_every_market_is_finished_at_the_scheduled_evening_run():
    """21:30 UTC is 30 minutes after New York and Toronto close in winter; the
    scheduled run must keep seeing that day's prices."""
    from datetime import date
    from trading_algo.regions import REGIONS
    run = datetime(2026, 12, 21, 21, 30, tzinfo=ZoneInfo("UTC"))
    for region in REGIONS.values():
        assert calendars.session_finished(region, date(2026, 12, 21), run), region.key
