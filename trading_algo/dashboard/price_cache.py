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

_guard = threading.Lock()                       # protects the two dicts below
_locks: dict[Any, threading.Lock] = {}          # one lock per key (single-flight)
_entries: dict[Any, dict] = {}                  # key -> {value, at, error, error_at}


def _evict(now: float) -> None:
    """Drop entries too old to be served even as stale, so the dict stays bounded."""
    with _guard:
        for k in [k for k, e in _entries.items()
                  if (e.get("at") is not None or e.get("error_at") is not None)
                  and now - max(e.get("at", -1e18), e.get("error_at", -1e18))
                  > STALE_MAX_SECONDS
                  and not _locks[k].locked()]:      # never under a running load
            _entries.pop(k, None)
            _locks.pop(k, None)


def _get(key: Any, load: Callable[[], Any], clock: Callable[[], float]) -> Any:
    """Single-flight, failure-aware read. Callers waiting on a load receive ITS
    outcome (a failure included), so an outage costs one download attempt, not
    one per visitor; after a failure nothing is downloaded for
    RETRY_AFTER_FAILURE_SECONDS; and a failing refresh serves the last good value
    while it is at most STALE_MAX_SECONDS old."""
    _evict(clock())
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        now = clock()
        e = _entries.setdefault(key, {})
        has_value = "value" in e
        stale_ok = has_value and now - e["at"] <= STALE_MAX_SECONDS
        if has_value and now - e["at"] < TTL_SECONDS:
            return e["value"]
        if "error" in e and now - e["error_at"] < RETRY_AFTER_FAILURE_SECONDS:
            if stale_ok:
                return e["value"]
            raise e["error"]
        try:
            value = load()
        except Exception as exc:
            e["error"], e["error_at"] = exc, clock()
            if stale_ok:
                print(f"[price_cache] refresh of {key[0]} failed ({exc!r}); "
                      f"serving the last good value", file=sys.stderr)
                return e["value"]
            raise
        e.clear()
        e["value"], e["at"] = value, clock()
        return value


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
