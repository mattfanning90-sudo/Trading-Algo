"""Share one market-data download between every visitor of the public site.

Each dashboard refresh used to download every region's prices from Yahoo, and an
open tab refreshes every 5 s. On a public site that could get the host's address
blocked (and the worker's trading runs share it). Everything a request needs from
the market goes through here: one download per key per ``TTL_SECONDS``, however
many visitors ask. Single-flight: callers arriving while a load is running wait
for it instead of starting their own. A failed load is never cached.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

import pandas as pd

TTL_SECONDS = 900          # 15 minutes

_guard = threading.Lock()                       # protects the two dicts below
_locks: dict[Any, threading.Lock] = {}          # one lock per key (single-flight)
_entries: dict[Any, tuple[float, Any]] = {}     # key -> (loaded_at, value)


def _get(key: Any, load: Callable[[], Any], clock: Callable[[], float]) -> Any:
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        hit = _entries.get(key)
        if hit is not None and clock() - hit[0] < TTL_SECONDS:
            return hit[1]
        value = load()                    # an exception leaves nothing cached
        _entries[key] = (clock(), value)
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
    """Cached ``paper_trade.fx_snapshot`` (one FX download per set of regions).
    ``prev`` is part of the key, so a book's carried-forward rate is never
    served to a book with a different one."""
    from .. import paper_trade
    if synthetic:
        return paper_trade.fx_snapshot(True, prev=prev, regions=regions)
    key = ("fxsnap", tuple(regions), tuple(sorted((prev or {}).items())))
    return _get(key, lambda: paper_trade.fx_snapshot(False, prev=prev, regions=regions),
                clock)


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
