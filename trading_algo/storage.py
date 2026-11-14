"""Backend switch for paper-trading books: Postgres when ``DATABASE_URL`` is
set, otherwise SQLite + JSON files (today's behaviour, byte-for-byte).

When ``DATABASE_URL`` is set Postgres (``pg_store``) is the source of truth for
books and documents; the JSON mirror next to the SQLite file is FILE MODE ONLY
(``write_mirror`` / ``read_mirror`` / ``mirror_names`` are no-ops there). The
SQLite description below is the file-mode design.

Postgres mode keys books by ``basename(db_path)`` and documents by
``basename(path)`` and IGNORES the directory: setting ``MOMENTUM_STATE_DIR`` /
``FX_STATE_DIR`` does NOT isolate anything once ``DATABASE_URL`` is set.

SQLite-backed store for paper-trading books — plus a crash-safe JSON writer.

Every paper book (equity sleeve set or FX account) is a single nested ``dict``
that used to live only in a per-account ``*.json`` file, rewritten in place on
each run. An in-place ``open(path, "w")`` is not crash-safe: a process that dies
mid-write leaves a truncated, unparseable file with no backup.

This module gives the books a real datastore without adding a dependency
(``sqlite3`` is in the standard library) or forcing a schema onto the evolving
state dict. Each book is stored as one row — ``account -> JSON blob`` — in a
single SQLite file per state directory. SQLite gives us:

* **Atomic, durable writes** — a commit either lands whole or not at all, so a
  crash can no longer truncate a book.
* **Per-write serialisation** — WAL mode plus a short busy-timeout make each
  individual commit atomic and ordered, so two writers never interleave inside a
  single ``db_save``. This does NOT make a whole *load -> modify -> save* cycle
  safe: the scheduler and a manual run can each load the same book, both save,
  and the later save silently clobbers the earlier one's changes (a lost update).
  Wrap the whole cycle in ``account_lock(name)`` to make it mutually exclusive.
* **One queryable file** per state dir instead of a directory of loose blobs.

The legacy JSON files are still written alongside the DB (see
``atomic_write_json`` and the ``paper_trade`` / ``fx_book`` callers) so the
dashboards, CI ``*.json`` globs and hand-editing workflows keep working, and a
book created before the DB existed is still read as a fallback. Making SQLite
the *sole* source of truth is tracked in ``BACKLOG.md``.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile

# Documents the worker must never overwrite on Postgres: they are produced off
# Railway (long research runs) and committed to git.
GIT_OWNED_PREFIXES = ("backtest_equity.json", "permtest_")

_BUSY_TIMEOUT_MS = 5_000

# Default directory for per-account lockfiles when a caller does not supply one.
# Callers that keep state in a specific directory (paper_trade / fx_book) should
# pass their own STATE_DIR so the lock sits alongside the data it guards.
_LOCK_DIR_DEFAULT = os.path.join(tempfile.gettempdir(), "trading_algo_locks")


@contextlib.contextmanager
def account_lock(name: str, lock_dir: str | None = None):
    """Hold an exclusive OS advisory lock for ONE account across its whole
    ``load -> modify -> save`` cycle, so a manual run and the scheduler cannot
    interleave and clobber each other's writes.

    SQLite makes each individual commit atomic but does not stop a read-modify-
    write race across two processes (see the module docstring); this closes that
    gap by wrapping the cycle in an ``fcntl.flock`` on a per-account lockfile.

    Acquisition blocks until the lock is free. The lock directory is created if
    missing, and the lock is ALWAYS released on exit — including when the body
    raises. Importing ``storage`` never requires ``fcntl`` (imported lazily), so
    the module still loads on platforms without it.

    On Postgres the same guarantee comes from a session advisory lock
    (``pg_store.advisory_lock("book:" + name)``); ``lock_dir`` is ignored.
    """
    if using_postgres():
        from trading_algo import pg_store   # lazy: file mode never needs psycopg
        with pg_store.advisory_lock("book:" + name):
            yield
        return
    import fcntl                       # lazy: keep `storage` importable on Windows

    directory = lock_dir or _LOCK_DIR_DEFAULT
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{name}.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _connect(db_path: str) -> sqlite3.Connection:
    """Open ``db_path`` (creating its directory and the ``books`` table if
    needed) with WAL journalling and a busy-timeout so concurrent runs wait
    rather than raising ``database is locked``."""
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_MS / 1000)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS books ("
        "  account    TEXT PRIMARY KEY,"
        "  state      TEXT NOT NULL,"
        "  updated_at TEXT NOT NULL DEFAULT (datetime('now'))"
        ")"
    )
    return conn


def sqlite_load(db_path: str, account: str) -> dict | None:
    """Return the stored book for ``account``, or ``None`` if the DB or row is
    absent (so the caller can fall back to a legacy JSON file)."""
    if not os.path.exists(db_path):
        return None
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT state FROM books WHERE account = ?", (account,)
        ).fetchone()
    return json.loads(row[0]) if row else None


def sqlite_save(db_path: str, account: str, state: dict) -> None:
    """Upsert ``account``'s book as one atomic, durable transaction."""
    payload = json.dumps(state, indent=2, allow_nan=False)
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO books (account, state, updated_at) "
            "VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(account) DO UPDATE SET "
            "  state = excluded.state, updated_at = excluded.updated_at",
            (account, payload),
        )
        conn.commit()


def sqlite_accounts(db_path: str) -> list[str]:
    """Account names present in the DB (empty if the DB does not exist yet)."""
    if not os.path.exists(db_path):
        return []
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT account FROM books ORDER BY account").fetchall()
    return [r[0] for r in rows]


def _sqlite_has(db_path: str, account: str) -> bool:
    """True if ``account`` has a row in the DB."""
    if not os.path.exists(db_path):
        return False
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM books WHERE account = ?", (account,)
        ).fetchone()
    return row is not None


def _atomic_write_text(path: str, payload: str) -> None:
    """The one crash-safe write path: temp file in the same directory, ``fsync``,
    then ``os.replace`` (atomic on POSIX) over the target. A crash leaves either
    the old file or the new one — never a half-written one."""
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: str, state: dict) -> None:
    """Write ``state`` to ``path`` crash-safely (see ``_atomic_write_text``)."""
    # Serialise before touching the filesystem. Besides rejecting NaN/Infinity,
    # this guarantees a failed serialisation cannot leave a partial temp file.
    _atomic_write_text(path, json.dumps(state, indent=2, allow_nan=False))


# --- backend switch -----------------------------------------------------------

def using_postgres() -> bool:
    """True when ``DATABASE_URL`` is set and non-empty."""
    return bool(os.environ.get("DATABASE_URL"))


def _store(db_path: str) -> str:
    """Postgres ``store`` name for a book DB path (``paper_books.db`` / ``fx_books.db``)."""
    return os.path.basename(db_path)


def _pg():
    from trading_algo import pg_store   # lazy: file mode never needs psycopg
    return pg_store


def _pg_dumps(obj: dict, what: str, **dumps) -> str:
    """Serialise for Postgres ``json``, which rejects NaN/Infinity tokens: fail
    loudly here, naming ``what``, rather than with an opaque database error."""
    dumps["allow_nan"] = False
    try:
        return json.dumps(obj, **dumps)
    except ValueError as e:
        raise ValueError(f"{what}: cannot store NaN/Infinity in JSON ({e})") from e


def db_load(db_path: str, account: str) -> dict | None:
    """Return the stored book for ``account``, or ``None`` if absent. On Postgres
    the book is keyed by ``basename(db_path)``; the directory is ignored."""
    if using_postgres():
        pg = _pg()
        return pg.book_load(pg.shared(), _store(db_path), account)
    return sqlite_load(db_path, account)


def db_stamp(db_path: str, account: str):
    """Postgres only: when ``account``'s book last changed (``None`` if absent)."""
    pg = _pg()
    return pg.book_stamp(pg.shared(), _store(db_path), account)


def db_save(db_path: str, account: str, state: dict) -> None:
    """Upsert ``account``'s book as one atomic, durable transaction. On Postgres
    the book is keyed by ``basename(db_path)``; the directory is ignored."""
    if using_postgres():
        pg = _pg()
        payload = _pg_dumps(state, f"book {account!r}", indent=2)
        pg.book_save(pg.shared(), _store(db_path), account, payload)
        return
    sqlite_save(db_path, account, state)


def db_accounts(db_path: str) -> list[str]:
    """Account names present (sorted; empty if none). On Postgres the store is
    ``basename(db_path)``; the directory is ignored."""
    if using_postgres():
        pg = _pg()
        return pg.book_accounts(pg.shared(), _store(db_path))
    return sqlite_accounts(db_path)


def db_has(db_path: str, account: str) -> bool:
    """True if ``account`` has a stored book. On Postgres the store is
    ``basename(db_path)``; the directory is ignored."""
    if using_postgres():
        pg = _pg()
        return pg.book_has(pg.shared(), _store(db_path), account)
    return _sqlite_has(db_path, account)


# --- documents (champions, rosters, reports, ...) -------------------------------

class GitOwnedDocError(RuntimeError):
    """The worker tried to overwrite a document that is produced off Railway."""


def doc_owner(key: str) -> str:
    """``"git"`` for documents produced off Railway and committed, else ``"worker"``."""
    return "git" if key.startswith(GIT_OWNED_PREFIXES) else "worker"


def _read_json_file(path: str) -> dict | None:
    """Parsed JSON, or ``None`` ONLY if the file does not exist. Corrupt JSON or
    any other OSError propagates, as a direct ``json.load`` caller's would, so a
    damaged file is never mistaken for an absent one."""
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, NotADirectoryError):
        return None


def read_doc(path: str) -> dict | None:
    """Files: parsed JSON, ``None`` only if the file is missing (corrupt JSON
    raises). Postgres: the document keyed by ``basename(path)``; the directory
    is ignored."""
    if using_postgres():
        pg = _pg()
        return pg.doc_get(pg.shared(), os.path.basename(path))
    return _read_json_file(path)


def write_doc(path: str, obj: dict, *, allow_git_owned: bool = False, **dumps) -> None:
    """Write a document. ``dumps`` are ``json.dumps`` kwargs (default
    ``indent=2, allow_nan=False``) so existing writers keep their exact bytes.

    Postgres keys the document by ``basename(path)`` (the directory is ignored)
    and refuses git-owned keys unless ``allow_git_owned`` (the import tool)."""
    if using_postgres():
        key = os.path.basename(path)
        if doc_owner(key) == "git" and not allow_git_owned:
            raise GitOwnedDocError(
                f"{key} is owned by git: produce it off Railway and commit it")
        pg = _pg()
        payload = _pg_dumps(obj, key, **(dumps or {"indent": 2}))
        pg.doc_put(pg.shared(), key, payload, doc_owner(key))
        return
    payload = json.dumps(obj, **(dumps or {"indent": 2, "allow_nan": False}))
    _atomic_write_text(path, payload)


# --- JSON mirror (file mode only) -----------------------------------------------

def write_mirror(path: str, state: dict) -> None:
    """Write the legacy JSON mirror of a book. No-op on Postgres."""
    if not using_postgres():
        atomic_write_json(path, state)


def read_mirror(path: str) -> dict | None:
    """Read the legacy JSON mirror: ``None`` if missing (corrupt JSON raises);
    always ``None`` on Postgres."""
    if using_postgres():
        return None
    return _read_json_file(path)


def mirror_names(directory: str, prefix: str) -> list[str]:
    """Account names from ``<prefix><name>.json`` files in ``directory``,
    sorted; ``[]`` on Postgres or a missing directory."""
    if using_postgres():
        return []
    try:
        files = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(f[len(prefix):-len(".json")] for f in files
                  if f.startswith(prefix) and f.endswith(".json")
                  and len(f) > len(prefix) + len(".json"))
