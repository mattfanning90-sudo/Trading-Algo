"""Nightly export to ``main`` and bootstrap from ``main``.

    python -m trading_algo.worker.gitsync sync                 # live mode only
    python -m trading_algo.worker.gitsync bootstrap [--replace]  # any mode

``sync`` is the backup, the public site's data source and the way back to
GitHub: check out main, import the git-owned docs (so Postgres sees what a human
committed), export Postgres over ``state/``, commit, push. A rejected push is
retried by REDOING THE WHOLE CYCLE from a fresh checkout (never a rebase, which
a shallow clone may lack the history for; never a force push, which could erase
someone else's commit). Nothing here touches git config: identity is passed per
command with ``-c``.

Deletion is deliberately NOT automatic. A book or document that Postgres lacks
but main still holds is an ORPHAN: it is kept, and one ``worker_gitsync_orphans``
warning names it. If a wrong or empty DATABASE_URL were allowed to delete, one
bad night would commit the removal of every book, blank the public site and cut
the way back to GitHub. For the same reason a snapshot with ZERO books is
refused outright (``worker_gitsync_refused``). Removing a book for real is a
manual ``git rm``.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import gc
import glob
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from trading_algo import state_io
from trading_algo.notifications import notify
from trading_algo.worker.runner import redact_secrets

REPO = "mattfanning90-sudo/Trading-Algo"
# Env var: base64 of an SSH private key that can write to REPO only (a "deploy key").
# "SECRET" in the name is what makes the log and web redaction cover it.
DEPLOY_KEY = "GITHUB_DEPLOY_KEY_SECRET"
# GitHub's published host key: https://api.github.com/meta (ssh_keys).
GITHUB_HOST_KEY = ("github.com ssh-ed25519 "
                   "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl")  # pragma: allowlist secret
_KEY_DIR = "gitsync-ssh-"
DEFAULT_WORKDIR = "/tmp/trading-algo-repo"  # nosec B108 - the worker container has one user
COMMIT_MESSAGE = "chore(state): nightly export from Railway [skip ci]"
ATTEMPTS = 3
_IDENTITY = ["-c", "user.name=trading-algo-worker",
             "-c", "user.email=noreply@users.noreply.github.com"]


class GitSyncError(RuntimeError):
    """A git step failed; the message is already redacted."""

    def __init__(self, message: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


def remote_url() -> str:
    if os.environ.get(DEPLOY_KEY):
        return f"git@github.com:{REPO}.git"
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        return f"https://x-access-token:{token}@github.com/{REPO}.git"
    return f"https://github.com/{REPO}.git"


def redact(text: str) -> str:
    """Remove the GitHub token (whatever its length) and every other secret-named value."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        text = text.replace(token, "[redacted]")
    return redact_secrets(text)


def _remove_stale_keys() -> None:
    """A killed run can't clean up after itself. Older than an hour means dead: a step
    is stopped after 30 minutes."""
    for d in glob.glob(os.path.join(tempfile.gettempdir(), _KEY_DIR + "*")):
        with contextlib.suppress(OSError):
            if time.time() - os.path.getmtime(d) > 3600:
                shutil.rmtree(d)


@contextlib.contextmanager
def _ssh_env():
    """The environment for one git command: ``None`` (inherit) unless a deploy key is
    set, in which case the key is on disk, owner-only, just while the command runs."""
    secret = os.environ.get(DEPLOY_KEY)
    if not secret:
        yield None
        return
    try:
        key = base64.b64decode("".join(secret.split()), validate=True)   # line breaks are harmless
    except ValueError:
        raise GitSyncError(f"{DEPLOY_KEY} is not valid base64") from None
    with tempfile.TemporaryDirectory(prefix=_KEY_DIR) as d:
        key_path, hosts_path = os.path.join(d, "key"), os.path.join(d, "known_hosts")
        with open(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(key)
        with open(hosts_path, "w") as f:
            f.write(GITHUB_HOST_KEY + "\n")
        ssh = ["ssh", "-F", "/dev/null", "-i", key_path, "-o", "IdentitiesOnly=yes",
               "-o", "BatchMode=yes", "-o", "ConnectTimeout=30",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
               "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={hosts_path}"]
        yield {**os.environ, "GIT_SSH_COMMAND": shlex.join(ssh)}


def _git(workdir: str, *args: str) -> str:
    """Run ``git <args>`` in ``workdir``; return stdout. Failure raises a redacted GitSyncError."""
    cmd = ["git", *args]
    try:
        with _ssh_env() as env:
            p = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, env=env)
    except OSError as e:
        raise GitSyncError(redact(f"git could not run: {e}")) from None
    if p.returncode != 0:
        raise GitSyncError(redact(
            f"git {' '.join(args)} failed (exit {p.returncode}): {(p.stderr or p.stdout).strip()}"),
            p.returncode)
    return p.stdout


MARKER = os.path.join(".git", "trading-algo-gitsync")


def _require_ours(workdir: str) -> None:
    """Refuse to reset, clean or delete a directory gitsync did not clone itself:
    ``--workdir`` may be pointed at a real repo, and these steps destroy work."""
    if not os.path.exists(os.path.join(workdir, MARKER)):
        raise GitSyncError(f"{workdir} is not a gitsync working copy (no .git/trading-algo-gitsync "
                           "marker) - refusing to reset or delete it")


def checkout(workdir: str, remote: str) -> None:
    """Make ``workdir`` an exact, clean copy of origin/main. If an existing
    gitsync workdir will not update (e.g. a stale ``index.lock`` from a git
    process the runner killed), say why, delete it and re-clone ONCE rather than
    fail every night."""
    if not os.path.isdir(os.path.join(workdir, ".git")):
        return _checkout(workdir, remote)
    _require_ours(workdir)
    try:
        _checkout(workdir, remote)
    except GitSyncError as e:
        print(f"[gitsync] checkout failed, re-cloning once: {redact(str(e))}", flush=True)
        _require_ours(workdir)
        shutil.rmtree(workdir)
        _checkout(workdir, remote)


@contextlib.contextmanager
def _exclusive(workdir: str):
    """One gitsync per workdir: a non-blocking flock on ``<workdir>.lock``."""
    path = os.path.abspath(workdir).rstrip("/") + ".lock"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise GitSyncError(f"another gitsync is already running on {workdir}") from None
        _remove_stale_keys()
        yield


def _checkout(workdir: str, remote: str) -> None:
    if not os.path.isdir(os.path.join(workdir, ".git")):
        os.makedirs(os.path.dirname(os.path.abspath(workdir)), exist_ok=True)
        _git(os.path.dirname(os.path.abspath(workdir)),
             "clone", "--depth", "1", "--branch", "main", remote, os.path.abspath(workdir))
        with open(os.path.join(workdir, MARKER), "w") as f:
            f.write("created by trading_algo.worker.gitsync\n")
        return
    _git(workdir, "remote", "set-url", "origin", remote)   # the token may have rotated
    _git(workdir, "fetch", "--depth", "1", "origin", "main")
    _git(workdir, "reset", "--hard", "origin/main")
    _git(workdir, "clean", "-fdx")   # leftovers (incl. ignored -wal/-shm) from a failed cycle


def _needs_finalising(path: str) -> bool:
    """True if the store is in WAL mode (header bytes 18-19 are 2) or has a sidecar.
    Switching modes bumps the file's change counter, so only do it when needed."""
    if not os.path.exists(path):
        return False
    if os.path.exists(path + "-wal") or os.path.exists(path + "-shm"):
        return True
    with open(path, "rb") as f:
        head = f.read(20)
    return len(head) == 20 and head[18] == 2 and head[19] == 2


def make_self_contained(state_dir: str) -> None:
    """Checkpoint every exported SQLite store into its main file (and leave WAL
    mode so the sidecars are deleted), then prove no
    -wal/-shm sidecar remains: those are git-ignored, so a commit that depended
    on them would silently lose data."""
    # storage.sqlite_save leaves its connection to the garbage collector (a
    # reference cycle), and an open connection holds the file locked.
    gc.collect()
    for store in state_io.BOOK_STORES:
        path = os.path.join(state_dir, store)
        if not _needs_finalising(path):
            continue   # untouched since checkout: leave its bytes alone
        conn = sqlite3.connect(path, timeout=5)
        try:
            busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            # Leaving WAL mode removes -wal/-shm, which closing alone does not
            # reliably do; the next storage.sqlite_* call switches it back.
            conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.Error as e:
            raise GitSyncError(f"{store}: could not checkpoint its write-ahead log ({e})") from None
        finally:
            conn.close()
        if busy:
            raise GitSyncError(f"{store}: could not checkpoint its write-ahead log (busy)")
    left = [f for f in sorted(os.listdir(state_dir)) if f.endswith(("-wal", "-shm"))]
    if left:
        raise GitSyncError("refusing to commit: write-ahead sidecar(s) still present: " + ", ".join(left))


def _has_staged(workdir: str) -> bool:
    """``git diff --cached --quiet`` exits 0 for no changes, 1 for changes."""
    try:
        _git(workdir, "diff", "--cached", "--quiet")
        return False
    except GitSyncError as e:
        if e.returncode == 1:
            return True
        raise


def _db_accounts(db: str) -> set[str]:
    """Accounts in a ``.db``, read-only so the file's bytes are not disturbed
    (``storage.sqlite_accounts`` would switch it to WAL and bump its change counter)."""
    if not os.path.exists(db):
        return set()
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return {r[0] for r in conn.execute("SELECT account FROM books")}
        finally:
            conn.close()
    except sqlite3.Error:
        return set()


def _orphans(state: str) -> list[str]:
    """Worker-owned books/docs in the checkout that Postgres no longer holds."""
    from trading_algo import pg_store, storage
    conn = pg_store.shared()
    out: list[str] = []
    for store, prefix in state_io.BOOK_STORES.items():
        have = set(pg_store.book_accounts(conn, store))
        out += [f"{store} book '{a}'" for a in sorted(_db_accounts(os.path.join(state, store))
                                      | set(state_io._mirror_accounts(state, prefix))) if a not in have]
    docs = set(pg_store.doc_keys(conn, owner="worker"))
    out += [f"document {n}" for n in state_io._doc_names(state)
            if storage.doc_owner(n) == "worker" and n not in docs]
    return out


def _cycle(workdir: str, remote: str) -> bool:
    """checkout -> import git-owned -> export -> commit. True if a commit was made."""
    checkout(workdir, remote)
    state = os.path.join(workdir, "state")
    os.makedirs(state, exist_ok=True)
    state_io.import_dir(state, git_owned_only=True)
    counts = state_io.export_dir(state)
    if counts["books"] == 0:
        msg = ("The nightly state export was refused: the database holds no books at all, "
               "which usually means the wrong or an empty database. Nothing was committed.")
        notify("worker_gitsync_refused", msg, level="error")
        raise GitSyncError(msg)
    orphans = _orphans(state)
    if orphans:
        notify("worker_gitsync_orphans",
               "GitHub still holds items the database no longer has (kept, not deleted): "
               + "; ".join(orphans) + ". Remove them by hand if they were deleted on purpose.",
               level="warning")
    make_self_contained(state)
    _git(workdir, "add", "state/")
    if not _has_staged(workdir):
        return False
    _git(workdir, *_IDENTITY, "commit", "-q", "-m", COMMIT_MESSAGE)
    return True


def sync(workdir: str, *, remote: str | None = None, push: bool = True) -> str:
    """Returns ``"committed"`` or ``"no-change"``. Raises GitSyncError after 3 failed pushes."""
    with _exclusive(workdir):
        return _sync(workdir, remote or remote_url(), push)


def _sync(workdir: str, remote: str, push: bool) -> str:
    last = ""
    for attempt in range(1, ATTEMPTS + 1):
        if not _cycle(workdir, remote):
            return "no-change"
        if not push:
            return "committed"
        try:
            _git(workdir, "push", "origin", "HEAD:main")
            return "committed"
        except GitSyncError as e:   # rejected: someone pushed first. Redo the whole cycle.
            last = str(e)
    msg = (f"The nightly state export could not be pushed to GitHub after {ATTEMPTS} attempts. "
           "Nothing was lost: the books are safe in the database, and the next run will retry.")
    notify("worker_gitsync_failed", msg, level="error")
    raise GitSyncError(f"{msg} Last error: {last}")


def bootstrap(workdir: str, *, remote: str | None = None, replace: bool) -> dict[str, int]:
    """Load Postgres from main's ``state/`` (``replace`` empties it first)."""
    with _exclusive(workdir):
        checkout(workdir, remote or remote_url())
        return state_io.import_dir(os.path.join(workdir, "state"), replace=replace)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading_algo.worker.gitsync")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("sync", "bootstrap"):
        p = sub.add_parser(name)
        p.add_argument("--workdir", default=DEFAULT_WORKDIR)
        p.add_argument("--remote", default=None)
        if name == "bootstrap":
            p.add_argument("--replace", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "sync" and os.environ.get("WORKER_MODE", "trial") != "live":
        print("gitsync sync only runs when WORKER_MODE=live; this worker is in trial mode, "
              "so it will not write to GitHub.", file=sys.stderr)
        return 2
    try:
        if args.cmd == "sync":
            print(sync(args.workdir, remote=args.remote))
        else:
            print(bootstrap(args.workdir, remote=args.remote, replace=args.replace))
    except GitSyncError as e:
        print(redact(str(e)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
