"""Two-way conversion between a ``state/`` directory and Postgres.

``import`` seeds Postgres from a directory (trial start, the switch, the nightly
import of git-owned docs). ``export`` writes Postgres back out in today's exact
file format (the nightly backup commit AND the way back to GitHub). ``compare``
proves two directories hold the same books and worker-owned documents.

Documents travel as TEXT, not as parsed objects: Postgres ``json`` keeps the
input text verbatim (PostgreSQL 16 docs, section 8.14), so import stores each
file's exact text and export writes it back byte-for-byte. Books are re-serialised
with ``indent=2, allow_nan=False`` -- the same format SQLite rows and JSON mirrors
use today -- so they also round-trip byte-for-byte when today's code wrote them.

    python -m trading_algo.state_io import --from DIR [--replace] [--git-owned-only]
    python -m trading_algo.state_io export --to DIR
    python -m trading_algo.state_io compare A B        # exit 1 if they differ
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

from trading_algo import storage

BOOK_STORES = {"paper_books.db": "paper_state_", "fx_books.db": "fx_state_"}
JOB_RUNS = "job_runs.json"


def _is_book_mirror(name: str) -> bool:
    return name.startswith(tuple(BOOK_STORES.values())) and name.endswith(".json")


def _doc_names(directory: str) -> list[str]:
    """Top-level ``*.json`` files that are documents (not book mirrors, not job_runs)."""
    return sorted(f for f in os.listdir(directory)
                  if f.endswith(".json") and f != JOB_RUNS and not _is_book_mirror(f)
                  and os.path.isfile(os.path.join(directory, f)))


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", newline="") as f:   # newline="": keep CRLF as-is
        return f.read()


def _reject_constant(token: str):
    raise ValueError(f"non-finite JSON constant {token}")


def _checked_text(path: str) -> str:
    """The file's exact text, after proving it is JSON Postgres will accept."""
    text = _read_text(path)
    name = os.path.basename(path)
    try:
        json.loads(text, parse_constant=_reject_constant)
    except ValueError as e:   # JSONDecodeError is a ValueError
        raise ValueError(f"{name}: not storable as JSON ({e})") from e
    return text


def _mirror_accounts(directory: str, prefix: str) -> list[str]:
    """Account names from ``<prefix><name>.json`` files (reads the directory
    directly: ``storage.mirror_names`` returns ``[]`` once DATABASE_URL is set)."""
    return sorted(f[len(prefix):-len(".json")] for f in os.listdir(directory)
                  if f.startswith(prefix) and f.endswith(".json")
                  and len(f) > len(prefix) + len(".json"))


def _accounts(directory: str, store: str, prefix: str) -> list[str]:
    return sorted(set(storage.sqlite_accounts(os.path.join(directory, store)))
                  | set(_mirror_accounts(directory, prefix)))


def _load_book(directory: str, store: str, prefix: str, account: str) -> dict | None:
    """The engines' precedence: the SQLite row if one exists, else the JSON mirror.
    Always reads files, whatever DATABASE_URL says."""
    state = storage.sqlite_load(os.path.join(directory, store), account)
    if state is not None:
        return state
    path = os.path.join(directory, f"{prefix}{account}.json")
    if not os.path.exists(path):
        return None
    try:
        return json.loads(_read_text(path))
    except ValueError as e:
        raise ValueError(f"{os.path.basename(path)}: unreadable book mirror ({e})") from e


def import_dir(src: str, *, replace: bool = False, git_owned_only: bool = False) -> dict[str, int]:
    """Seed Postgres from ``src`` in ONE transaction: any failure leaves it unchanged."""
    if not storage.using_postgres():
        raise SystemExit("state_io import needs DATABASE_URL (Postgres) to be set")
    if replace and git_owned_only:
        raise SystemExit("--replace truncates books too; it cannot be combined with --git-owned-only")
    if not os.path.isdir(src):
        raise SystemExit(f"not a directory: {src}")
    from trading_algo import pg_store
    conn = pg_store.shared()
    pg_store.migrate(conn)
    books = docs = 0
    with conn.transaction():
        if replace:
            conn.execute("TRUNCATE books, docs, job_runs")
        if not git_owned_only:
            for store, prefix in BOOK_STORES.items():
                for account in _accounts(src, store, prefix):
                    state = _load_book(src, store, prefix, account)
                    if state is not None:
                        # On the transaction's own connection, never via shared():
                        # a reset of shared() mid-import must not let a write escape.
                        pg_store.book_save(conn, store, account,
                                           json.dumps(state, indent=2, allow_nan=False))
                        books += 1
        for name in _doc_names(src):
            owner = storage.doc_owner(name)
            if git_owned_only and owner != "git":
                continue
            pg_store.doc_put(conn, name, _checked_text(os.path.join(src, name)), owner=owner)
            docs += 1
    return {"books": books, "docs": docs}


def _iso(v: object) -> object:
    """Timestamps as ISO 8601 in UTC (the session timezone must not leak into a backup)."""
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat()
    return v


def _stored_text(db: str, account: str) -> str | None:
    """The raw JSON text a ``.db`` holds for ``account``, unparsed (a parsed
    comparison cannot tell 100 from 100.0 or true from 1).

    Opens with ``mode=ro`` so this never writes a row, but on a WAL-mode db SQLite
    still creates ``-wal``/``-shm`` sidecars: gitsync's finalise step cleans them,
    a plain ``state_io export`` may leave them behind."""
    if not os.path.exists(db):
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT state FROM books WHERE account = ?", (account,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def export_dir(dst: str) -> dict[str, int]:
    """Write Postgres out to ``dst`` in today's file format. Overwrites the files
    it writes, leaves everything else alone, never deletes. Skips git-owned docs."""
    if not storage.using_postgres():
        raise SystemExit("state_io export needs DATABASE_URL (Postgres) to be set")
    from trading_algo import pg_store
    conn = pg_store.shared()
    os.makedirs(dst, exist_ok=True)
    # ALL reads happen in ONE REPEATABLE READ, READ ONLY transaction, so the
    # export is a single consistent snapshot (a book and the docs about it can
    # never come from different moments). In autocommit mode ``conn.transaction()``
    # issues a plain BEGIN, so the isolation level is set by the first statement:
    # https://www.psycopg.org/psycopg3/docs/basic/transactions.html
    # https://www.postgresql.org/docs/16/sql-set-transaction.html
    # Files are written after the transaction closes: it stays short.
    books_out: list[tuple[str, str, dict]] = []
    docs_out: list[tuple[str, str]] = []
    cols = ["id", "job", "slot", "started_at", "finished_at", "status", "verdict", "manual"]
    # ``log`` (captured job output) is deliberately not exported: this file is
    # committed to git, and job logs can carry paths or error text.
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for store, prefix in BOOK_STORES.items():
            for account in pg_store.book_accounts(conn, store):
                state = pg_store.book_load(conn, store, account)
                if state is not None:
                    books_out.append((store, account, state))
        for key in pg_store.doc_keys(conn, owner="worker"):
            text = pg_store.doc_text(conn, key)
            assert text is not None
            docs_out.append((key, text))
        rows = conn.execute(f"SELECT {', '.join(cols)} FROM job_runs ORDER BY id").fetchall()  # nosec B608 - cols is the literal list above
    for store, account, state in books_out:
        prefix = BOOK_STORES[store]
        storage.atomic_write_json(os.path.join(dst, f"{prefix}{account}.json"), state)
        db = os.path.join(dst, store)
        # sqlite_save stamps updated_at, so saving an unchanged book would still
        # rewrite the .db bytes and make every nightly sync a commit.
        if _stored_text(db, account) != json.dumps(state, indent=2, allow_nan=False):
            storage.sqlite_save(db, account, state)
    for key, text in docs_out:
        storage._atomic_write_text(os.path.join(dst, key), text)
    books, docs = len(books_out), len(docs_out)
    runs = [{c: _iso(v) for c, v in zip(cols, row)} for row in rows]
    storage._atomic_write_text(os.path.join(dst, JOB_RUNS), json.dumps(runs, indent=2))
    return {"books": books, "docs": docs, "job_runs": len(runs)}


def _canon(obj: object) -> str:
    """Canonical JSON text: key order ignored, but 100 != 100.0, true != 1, -0.0 != 0.0
    (Python's ``==`` would call each pair equal)."""
    return json.dumps(obj, sort_keys=True, allow_nan=False)


def _diff_keys(a: object, b: object) -> str:
    if isinstance(a, dict) and isinstance(b, dict):
        keys = sorted(k for k in a.keys() | b.keys()
                      if k not in a or k not in b or _canon(a[k]) != _canon(b[k]))
        return "differs at key" + ("s " if len(keys) > 1 else " ") + ", ".join(repr(k) for k in keys)
    return "differs"


def compare(a: str, b: str) -> list[str]:
    """Differences between two state dirs (empty means equal): books by the
    engines' precedence, worker-owned docs by parsed JSON. Git-owned docs and
    job_runs.json are not compared."""
    out: list[str] = []
    for store, prefix in BOOK_STORES.items():
        for account in sorted(set(_accounts(a, store, prefix)) | set(_accounts(b, store, prefix))):
            sa, sb = (_load_book(d, store, prefix, account) for d in (a, b))
            label = f"book {store}/{account}"
            if sa is None or sb is None:
                out.append(f"{label}: missing in {'first' if sa is None else 'second'} directory")
            elif _canon(sa) != _canon(sb):
                out.append(f"{label}: {_diff_keys(sa, sb)}")
    names = {n for d in (a, b) for n in _doc_names(d) if storage.doc_owner(n) == "worker"}
    for name in sorted(names):
        pa, pb = (os.path.join(d, name) for d in (a, b))
        ea, eb = os.path.exists(pa), os.path.exists(pb)
        if not (ea and eb):
            out.append(f"doc {name}: missing in {'second' if ea else 'first'} directory")
        elif _canon(json.loads(_read_text(pa))) != _canon(json.loads(_read_text(pb))):
            out.append(f"doc {name}: {_diff_keys(json.loads(_read_text(pa)), json.loads(_read_text(pb)))}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading_algo.state_io", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import", help="seed Postgres from a state/ directory")
    imp.add_argument("--from", dest="src", required=True)
    imp.add_argument("--replace", action="store_true", help="truncate books, docs and job_runs first")
    imp.add_argument("--git-owned-only", action="store_true", help="import only git-owned documents")
    exp = sub.add_parser("export", help="write Postgres out as a state/ directory")
    exp.add_argument("--to", dest="dst", required=True)
    cmp_ = sub.add_parser("compare", help="diff two state/ directories (exit 1 if they differ)")
    cmp_.add_argument("a")
    cmp_.add_argument("b")
    args = ap.parse_args(argv)
    if args.cmd == "import":
        print(import_dir(args.src, replace=args.replace, git_owned_only=args.git_owned_only))
        return 0
    if args.cmd == "export":
        print(export_dir(args.dst))
        return 0
    diffs = compare(args.a, args.b)
    for line in diffs:
        print(line)
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
