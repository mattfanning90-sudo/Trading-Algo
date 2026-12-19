"""Postgres store for paper-trading books, shared docs and job runs.

The ONLY module that imports psycopg. ``storage.py`` switches to it when
``DATABASE_URL`` is set; without it nothing here is imported, so the offline
suite and the SQLite path never need psycopg installed.

Books and docs are stored as ``json`` (not ``jsonb``) so Postgres keeps the
caller's text and key order verbatim (PostgreSQL 16 docs, section 8.14). The
caller serialises; this module never re-encodes a payload.
"""
from __future__ import annotations

import contextlib
import os
import threading
import uuid
from collections.abc import Iterator

import psycopg
from psycopg import sql

_DDL = """
CREATE TABLE IF NOT EXISTS books (store text NOT NULL, account text NOT NULL, state json NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (store, account));
CREATE TABLE IF NOT EXISTS docs (key text PRIMARY KEY, owner text NOT NULL CHECK (owner IN ('worker','git')),
  body json NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS job_runs (id bigserial PRIMARY KEY, job text NOT NULL, slot timestamptz NOT NULL,
  started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
  status text NOT NULL DEFAULT 'running' CHECK (status IN ('running','ok','failed','abandoned')),
  verdict text CHECK (verdict IN ('pass','error','unknown')), log text NOT NULL DEFAULT '', manual boolean NOT NULL DEFAULT false,
  UNIQUE (job, slot));
"""

_shared: psycopg.Connection | None = None
_shared_lock = threading.Lock()   # the site is multi-threaded: one first connection


TCP_PARAMS = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10,
              "keepalives_count": 3, "tcp_user_timeout": 60000}


def connect(url: str | None = None) -> psycopg.Connection:
    """Open a new autocommit connection; ``url`` defaults to ``$DATABASE_URL``."""
    # connect_timeout (libpq, seconds): never hang a request on an unreachable host.
    # TCP keepalives + tcp_user_timeout (ms): a silently dead peer (the usual
    # failure behind a cloud proxy) is noticed in ~60 s, not after the OS default
    # of hours. Passed as kwargs, which psycopg merges over the conninfo, so they
    # sit alongside whatever the URL already carries (e.g. the worker's
    # server-side ``options``):
    # https://www.postgresql.org/docs/16/libpq-connect.html#LIBPQ-PARAMKEYWORDS
    # https://www.psycopg.org/psycopg3/docs/api/connections.html#psycopg.Connection.connect
    return psycopg.connect(url or os.environ["DATABASE_URL"], autocommit=True,
                           connect_timeout=10, **TCP_PARAMS)


def shared() -> psycopg.Connection:
    """Per-process connection, recreated if it was closed or has broken."""
    global _shared
    with _shared_lock:
        if _shared is None or _shared.closed or _shared.broken:
            _shared = connect()
        return _shared


def peek_shared() -> psycopg.Connection | None:
    """The current shared connection, or None; never creates one."""
    return _shared


def reset_shared(conn: psycopg.Connection | None = None) -> None:
    """Close the shared connection (tests call this between backends). Given
    ``conn`` (the one a caller saw fail), reset only if it is still the current
    one, so a thread that already reconnected is not knocked off again."""
    global _shared
    with _shared_lock:
        if conn is not None and conn is not _shared:
            return
        if _shared is not None and not _shared.closed:
            _shared.close()
        _shared = None


def migrate(conn: psycopg.Connection) -> None:
    """Create the tables if missing, and the website's read-only login when
    ``WEB_DB_PASSWORD`` is set. Idempotent; never called by the web service."""
    conn.execute(_DDL)
    password = os.environ.get("WEB_DB_PASSWORD")
    if password:
        _ensure_web_role(conn, os.environ.get("WEB_DB_ROLE", "web_ro"), password)


_WEB_TABLES = ("books", "docs", "job_runs")


def _ensure_web_role(conn: psycopg.Connection, role: str, password: str) -> None:
    """Create or re-password ``role`` (LOGIN) and give it read-only access.

    DDL cannot take bind parameters, so the names and the password are composed
    with ``psycopg.sql`` (Identifier / Literal), which quote them safely:
    https://www.psycopg.org/psycopg3/docs/api/sql.html
    """
    _refuse_unsafe_role(conn, role)
    name, pw = sql.Identifier(role), sql.Literal(password)
    # Attributes are pinned on create AND alter so the login can never be more
    # than a plain reader: https://www.postgresql.org/docs/16/sql-createrole.html
    attrs = sql.SQL("LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(pw)
    # One transaction (autocommit connection: transaction() issues BEGIN), so the
    # website's login never sits between REVOKE and GRANT with no privileges:
    # https://www.psycopg.org/psycopg3/docs/basic/transactions.html
    with conn.transaction():
        try:
            with conn.transaction():   # a savepoint: a failed CREATE must not abort the outer one
                conn.execute(sql.SQL("CREATE ROLE {} {}").format(name, attrs))
        except (psycopg.errors.DuplicateObject, psycopg.errors.UniqueViolation):
            # Already there, or another migrate won the race: rotate the password.
            conn.execute(sql.SQL("ALTER ROLE {} {}").format(name, attrs))
        schema = conn.execute("SELECT current_schema()").fetchone()[0]
        tables = sql.SQL(", ").join(sql.Identifier(schema, t) for t in _WEB_TABLES)
        # Revoke first so the grants are exactly these and nothing left over.
        conn.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM {}").format(tables, name))
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(sql.Identifier(schema), name))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), name))
        conn.execute(sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(tables, name))


def _refuse_unsafe_role(conn: psycopg.Connection, role: str) -> None:
    """Raise ValueError (before any write) for a name this must never alter."""
    if not role:
        raise ValueError("WEB_DB_ROLE is empty; give the website's read-only login a name")
    if role.startswith("pg_"):
        raise ValueError(f"WEB_DB_ROLE {role!r} starts with pg_, which Postgres reserves for built-in roles")
    if conn.execute("SELECT current_user").fetchone()[0] == role:
        raise ValueError(f"WEB_DB_ROLE {role!r} is the role the worker itself logs in as; "
                         "choose a separate name for the read-only website login")
    row = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    if row and row[0]:
        raise ValueError(f"WEB_DB_ROLE {role!r} is an existing superuser; refusing to alter it")


def book_load(conn: psycopg.Connection, store: str, account: str) -> dict | None:
    row = conn.execute("SELECT state FROM books WHERE store = %s AND account = %s",
                       (store, account)).fetchone()
    return row[0] if row else None


def book_stamp(conn: psycopg.Connection, store: str, account: str):
    """The book's ``updated_at`` (cheap change-detector), or ``None`` if no row."""
    row = conn.execute("SELECT updated_at FROM books WHERE store = %s AND account = %s",
                       (store, account)).fetchone()
    return row[0] if row else None


def book_save(conn: psycopg.Connection, store: str, account: str, payload: str) -> None:
    """Upsert a book. ``payload`` is JSON text, stored as-is via a ``::json`` cast."""
    conn.execute(
        "INSERT INTO books (store, account, state) VALUES (%s, %s, %s::json) "
        "ON CONFLICT (store, account) DO UPDATE SET state = excluded.state, updated_at = now()",
        (store, account, payload))


def book_accounts(conn: psycopg.Connection, store: str) -> list[str]:
    rows = conn.execute('SELECT account FROM books WHERE store = %s ORDER BY account COLLATE "C"',
                        (store,)).fetchall()
    return [r[0] for r in rows]


def book_has(conn: psycopg.Connection, store: str, account: str) -> bool:
    return conn.execute("SELECT 1 FROM books WHERE store = %s AND account = %s",
                        (store, account)).fetchone() is not None


def doc_get(conn: psycopg.Connection, key: str) -> dict | None:
    row = conn.execute("SELECT body FROM docs WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def doc_put(conn: psycopg.Connection, key: str, payload: str, owner: str) -> None:
    """Upsert a doc. ``owner`` ('worker' or 'git') is enforced by a CHECK constraint."""
    conn.execute(
        "INSERT INTO docs (key, owner, body) VALUES (%s, %s, %s::json) "
        "ON CONFLICT (key) DO UPDATE SET owner = excluded.owner, body = excluded.body, "
        "updated_at = now()",
        (key, owner, payload))


def doc_text(conn: psycopg.Connection, key: str) -> str | None:
    """The doc's stored JSON text, byte-for-byte as written (``json`` keeps it verbatim)."""
    row = conn.execute("SELECT body::text FROM docs WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def doc_keys(conn: psycopg.Connection, prefix: str = "", owner: str | None = None) -> list[str]:
    """Sorted keys starting with ``prefix`` (matched literally, not as a LIKE
    pattern), optionally only those with this ``owner`` ('worker' or 'git')."""
    rows = conn.execute(
        'SELECT key FROM docs WHERE starts_with(key, %s) AND (%s::text IS NULL OR owner = %s) '
        'ORDER BY key COLLATE "C"', (prefix, owner, owner)).fetchall()
    return [r[0] for r in rows]


@contextlib.contextmanager
def advisory_lock(name: str) -> Iterator[None]:
    """Hold a session-level advisory lock on ``name`` on its own connection."""
    conn = connect()
    try:
        conn.execute("SELECT pg_advisory_lock(hashtext(%s))", (name,))
        yield
    finally:
        conn.close()   # closing the session releases the lock, even after an error


def try_leader(conn: psycopg.Connection) -> bool:
    """Non-blocking: True if this session now holds the worker-leader lock."""
    return bool(conn.execute("SELECT pg_try_advisory_lock(hashtext('worker:leader'))")
                .fetchone()[0])


def is_unreachable(exc: BaseException) -> bool:
    """True if ``exc`` means the database could not be reached (so callers need no psycopg)."""
    return isinstance(exc, psycopg.OperationalError)


def claim_run(conn: psycopg.Connection, job: str, slot, manual: bool,
              token: str | None = None) -> int | None:
    """Claim (job, slot) as a 'running' row; its id, or None if already claimed (UNIQUE).
    The row's log is stamped ``claim:<token>`` (finish_run overwrites it), so a caller
    retrying after a lost reply recognises its own committed row instead of mistaking
    it for a duplicate. ``conn`` must be autocommit, or the failed INSERT would
    poison the transaction."""
    tag = f"claim:{token or uuid.uuid4()}"
    try:
        row = conn.execute(
            "INSERT INTO job_runs (job, slot, manual, log) VALUES (%s, %s, %s, %s) RETURNING id",
            (job, slot, manual, tag)).fetchone()
    except psycopg.errors.UniqueViolation:
        ours = conn.execute(
            "SELECT id FROM job_runs WHERE job = %s AND slot = %s AND status = 'running' AND log = %s",
            (job, slot, tag)).fetchone()
        return int(ours[0]) if ours else None
    return int(row[0])


def finish_run(conn: psycopg.Connection, run_id: int, status: str, verdict: str | None,
               log: str) -> None:
    conn.execute(
        "UPDATE job_runs SET finished_at = now(), status = %s, verdict = %s, log = %s WHERE id = %s",
        (status, verdict, log, run_id))
