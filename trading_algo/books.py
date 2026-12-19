"""One seam for READING paper books (the website and the audit).

File mode reads the JSON mirror exactly as the dashboard and ``verify`` always
did; Postgres mode reads only Postgres, so a stale JSON file on disk can never
be shown. Directories are resolved through the engine modules at call time.
"""
from __future__ import annotations

import glob
import json
import os

from . import paper_trade, storage
from .forex import fx_book

KINDS = ("equity", "fx")
_PREFIX = {"equity": "paper_state_", "fx": "fx_state_"}


def _mod(kind: str):
    if kind not in _PREFIX:
        raise ValueError(f"unknown book kind {kind!r}")
    return paper_trade if kind == "equity" else fx_book


def _path(kind: str, account: str) -> str:
    return _mod(kind)._state_file(account)


def names(kind: str) -> list[str]:
    """Account names for ``kind``, sorted. File mode: the JSON files only."""
    mod = _mod(kind)
    if storage.using_postgres():
        return storage.db_accounts(mod._db_path())
    prefix = _PREFIX[kind]
    pattern = os.path.join(mod.STATE_DIR, f"{prefix}*.json")
    return [os.path.basename(p)[len(prefix):-len(".json")] for p in sorted(glob.glob(pattern))]


def exists(kind: str, account: str) -> bool:
    """True if the book is stored (file mode: its JSON mirror is on disk)."""
    if storage.using_postgres():
        return storage.db_has(_mod(kind)._db_path(), account)
    return os.path.exists(_path(kind, account))


def read(kind: str, account: str) -> dict:
    """The raw book, no migration or validation. Raises OSError/ValueError when
    unreadable (file mode) or KeyError when missing (Postgres)."""
    if storage.using_postgres():
        book = storage.db_load(_mod(kind)._db_path(), account)
        if book is None:
            raise KeyError(account)
        return book
    with open(_path(kind, account)) as fh:
        return json.load(fh)


_peek_cache: dict[str, tuple[float, dict | None]] = {}


_pg_cache: dict[tuple[str, str], tuple[object, dict | None]] = {}


def _peek_pg(kind: str, account: str) -> dict | None:
    """One cheap stamp query per poll; the whole book is re-read only when its
    ``updated_at`` moved (books can reach megabytes)."""
    db = _mod(kind)._db_path()
    key = (os.path.basename(db), account)
    stamp = storage.db_stamp(db, account)
    if stamp is None:
        _pg_cache.pop(key, None)
        return None
    hit = _pg_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    state = storage.db_load(db, account)
    if state is None:               # deleted between the two queries
        _pg_cache.pop(key, None)
        return None
    _pg_cache[key] = (stamp, state)
    return state


def peek(kind: str, account: str) -> dict | None:
    """The book for display, or None if absent. File mode: json.load with an
    mtime-keyed cache (state files change ~daily but the dashboard polls every
    5s)."""
    if storage.using_postgres():
        return _peek_pg(kind, account)
    path = _path(kind, account)
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        _peek_cache.pop(path, None)
        return None
    hit = _peek_cache.get(path)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    try:
        with open(path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        # Torn read (engine mid-save) or corrupt file: keep serving the last
        # good parse and retry on the next poll rather than dropping the book.
        if hit is not None and hit[1] is not None:
            return hit[1]
        _peek_cache[path] = (mtime, None)
        return None
    _peek_cache[path] = (mtime, state)
    return state
