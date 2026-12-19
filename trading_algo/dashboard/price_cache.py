"""Share one market-data download between every visitor of the public site.

Each dashboard refresh used to download every region's prices from Yahoo, and an
open tab refreshes every 5 s. On a public site that could get the host's address
blocked (and the worker's trading runs share it). Everything a request needs from
the market goes through here: one download per key per ``TTL_SECONDS``, however
many visitors ask. Single-flight: callers arriving while a load is running wait
for it and receive its outcome, a failure included. A failed key is not retried
for a minute, and a failing refresh serves the last good value for up to a day.
"""
from __future__ import annotations

import sys
import threading
import time
from typing import Any, Callable

import pandas as pd

TTL_SECONDS = 900          # 15 minutes: a value this young is served as is
RETRY_AFTER_FAILURE_SECONDS = 60   # after a failed load, no new download for this long
STALE_MAX_SECONDS = 24 * 3600      # a failing refresh may serve the last good value this old

WAIT_SECONDS = 15          # most a caller waits for another caller's load of its key

_guard = threading.Lock()                       # protects BOTH dicts (every insert/delete)
_locks: dict[Any, threading.Lock] = {}          # one lock per key (single-flight)
# key -> {"good": (value, loaded_at), "err": (repr, failed_at)}; each slot is
# replaced whole, so a reader never sees half of an update.
_entries: dict[Any, dict] = {}


class PriceUnavailable(Exception):
    """Prices cannot be served right now (a recent download failed, or another
    visitor's download is still running). A fresh instance per caller: a shared,
    re-raised exception would accumulate every caller's traceback."""


def _evict(now: float) -> None:
    """Drop entries too old to be served even as stale, so the dict stays bounded."""
    with _guard:
        def last_seen(e: dict) -> float:
            return max([slot[1] for slot in (e.get("good"), e.get("err")) if slot]
                       or [now])          # brand-new, still loading: not old

        for k in [k for k, e in _entries.items()
                  if now - last_seen(e) > STALE_MAX_SECONDS
                  and not (_locks.get(k) and _locks[k].locked())]:   # not under a load
            _entries.pop(k, None)
            _locks.pop(k, None)


def _stale(e: dict, now: float):
    """The last good value if it is at most STALE_MAX_SECONDS old, else None."""
    good = e.get("good")
    return good if good is not None and now - good[1] <= STALE_MAX_SECONDS else None


def _get(key: Any, load: Callable[[], Any], clock: Callable[[], float]) -> Any:
    """Single-flight, failure-aware read. Callers waiting on a load get the
    outcome it leaves behind, a failure included, so an outage costs one download
    attempt, not one per visitor; a waiter gives up after WAIT_SECONDS. After a
    failure nothing is downloaded for RETRY_AFTER_FAILURE_SECONDS, and a failing
    refresh serves the last good value while it is at most STALE_MAX_SECONDS old."""
    _evict(clock())
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
        e = _entries.setdefault(key, {})
    if not lock.acquire(timeout=WAIT_SECONDS):
        stale = _stale(e, clock())
        if stale is not None:
            return stale[0]
        raise PriceUnavailable("prices are still loading — try again shortly")
    try:
        now = clock()
        good, err = e.get("good"), e.get("err")
        stale = _stale(e, now)
        if good is not None and now - good[1] < TTL_SECONDS:
            return good[0]
        if err is not None and now - err[1] < RETRY_AFTER_FAILURE_SECONDS:
            if stale is not None:
                return stale[0]
            raise PriceUnavailable(f"prices unavailable: {err[0]}") from None
        try:
            value = load()
        except Exception as exc:
            e["err"] = (repr(exc), clock())
            if stale is not None:
                print(f"[price_cache] refresh of {key!r} failed ({exc!r}); "
                      f"serving the last good value", file=sys.stderr)
                return stale[0]
            raise
        e.pop("err", None)
        e["good"] = (value, clock())
        return value
    finally:
        lock.release()


def region_data(region, synthetic: bool, *, loader: Callable | None = None,
                clock: Callable[[], float] = time.monotonic
                ) -> tuple[pd.DataFrame, pd.Series]:
    """Cached ``(prices, index_px)`` for ``region``. ``loader`` defaults to
    ``paper_trade.latest_region_data``, looked up at call time. Synthetic data is
    free and offline, so it bypasses the cache."""
    if loader is None:
        from .. import paper_trade
        loader = paper_trade.latest_region_data
    if synthetic:
        return loader(region, True)
    return _get(("region", region.key), lambda: loader(region, False), clock)


def fx_snapshot(synthetic: bool, prev: dict | None, regions: list[str],
                *, clock: Callable[[], float] = time.monotonic) -> dict:
    """``paper_trade.fx_snapshot`` with one FX download per set of currencies.
    The cache holds fresh rates only; each call then applies its own
    carried-forward ``prev`` rate, so no book sees another book's carry."""
    from .. import fx, paper_trade
    from ..regions import get_region
    if synthetic:
        return paper_trade.fx_snapshot(True, prev=prev, regions=regions)
    currencies = tuple(sorted({get_region(k).currency for k in regions}))
    fresh = _get(("fxsnap", currencies),
                 lambda: paper_trade.fx_snapshot(False, prev=None, regions=regions),
                 clock)
    snap = dict(fresh)
    for c in currencies:
        if c not in snap:              # failed pair: this book's last good rate
            rate = fx.valid_rate((prev or {}).get(c))
            if rate is not None:
                snap[c] = rate
    return snap


def fx_table(currencies: list[str], base: str, start: str,
             *, clock: Callable[[], float] = time.monotonic) -> pd.DataFrame:
    """Cached ``fx.load_fx`` for the benchmark line (never synthetic: callers
    use ``fx.synthetic_fx`` directly)."""
    from .. import fx
    key = ("fxtable", base, start, tuple(sorted(currencies)))
    return _get(key, lambda: fx.load_fx(currencies, start, base=base), clock)


def clear() -> None:
    """Forget everything (tests)."""
    with _guard:
        _entries.clear()
        _locks.clear()
