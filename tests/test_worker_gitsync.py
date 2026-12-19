"""gitsync: nightly export to main, bootstrap from main. Local bare repos only."""
import base64
import json
import os
import shlex
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from trading_algo import state_io, storage
from trading_algo.worker import gitsync

SUBJECT = "chore(state): nightly export from Railway [skip ci]"
TOKEN = "ghp_SUPERSECRETTOKEN1234567890"


def _g(cwd, *args, check=True):
    p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=cwd, capture_output=True, text=True)
    if check and p.returncode:
        raise AssertionError(f"git {args}: {p.stderr}")
    return p.stdout.strip()


def _book(cash, **extra):
    return {"cash": cash, "positions": {}, **extra}


def _make_state(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    storage.sqlite_save(str(root / "paper_books.db"), "full", _book(100.5, n=1))
    storage.atomic_write_json(str(root / "paper_state_full.json"), _book(100.5, n=1))
    storage.sqlite_save(str(root / "fx_books.db"), "matt", _book(7.0))
    storage.atomic_write_json(str(root / "fx_state_matt.json"), _book(7.0))
    (root / "champions_matt.json").write_text('{ "b":1,\n "a" : [1, 2.50] }\n')
    (root / "permtest_matt.json").write_text('{"p": 0.5}')
    (root / "backtest_equity.json").write_text('{"s": 1}')
    gitsync.make_self_contained(str(root))   # rows must be in the .db file, not an ignored -wal


def _push_from_clone(url, tmp_path, name, edit):
    clone = tmp_path / name
    _g(tmp_path, "clone", "-q", "--branch", "main", url, str(clone))
    edit(clone)
    _g(clone, "add", "-A")
    _g(clone, "commit", "-q", "-m", name)
    _g(clone, "push", "-q", "origin", "HEAD:main")
    return _g(clone, "rev-parse", "HEAD")


@pytest.fixture
def remote(tmp_path):
    """(url, bare path): a bare repo seeded with a small state/ directory."""
    bare = tmp_path / "remote.git"
    _g(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    seed.mkdir()
    _g(seed, "init", "-q", "-b", "main")
    (seed / ".gitignore").write_text("*.db-wal\n*.db-shm\n")
    _make_state(seed / "state")
    _g(seed, "add", "-A")
    _g(seed, "commit", "-q", "-m", "seed")
    _g(seed, "push", "-q", f"file://{bare}", "HEAD:main")
    return f"file://{bare}", bare


@pytest.fixture
def pg_seeded(pg_backend, remote, tmp_path):
    state_io.import_dir(str(tmp_path / "seed" / "state"))
    return pg_backend


def _bump(cash):
    from trading_algo import pg_store
    pg_store.book_save(pg_store.shared(), "paper_books.db", "full",
                       json.dumps(_book(cash, n=2), indent=2))


def _show(bare, path):
    return subprocess.run(["git", "--git-dir", str(bare), "show", f"main:{path}"],
                          capture_output=True, check=True).stdout


def test_sync_commits_worker_files_and_leaves_git_owned_alone(pg_seeded, remote, tmp_path):
    url, bare = remote
    _bump(555.0)
    assert gitsync.sync(str(tmp_path / "wd"), remote=url) == "committed"
    assert _g(bare, "log", "-1", "--format=%s", "main").endswith("[skip ci]")
    assert _g(bare, "log", "-1", "--format=%s", "main") == SUBJECT
    assert _g(bare, "log", "-1", "--format=%an <%ae>", "main") == \
        "trading-algo-worker <noreply@users.noreply.github.com>"
    assert _show(bare, "state/permtest_matt.json") == b'{"p": 0.5}'
    assert _show(bare, "state/backtest_equity.json") == b'{"s": 1}'
    assert json.loads(_show(bare, "state/paper_state_full.json"))["cash"] == 555.0
    out = tmp_path / "blob.db"
    out.write_bytes(_show(bare, "state/paper_books.db"))
    assert storage.sqlite_load(str(out), "full")["cash"] == 555.0
    assert _g(tmp_path / "wd", "status", "--porcelain") == ""


def test_second_sync_is_no_change(pg_seeded, remote, tmp_path):
    url, bare = remote
    _bump(555.0)
    wd = str(tmp_path / "wd")
    assert gitsync.sync(wd, remote=url) == "committed"
    head = _g(bare, "rev-parse", "main")
    assert gitsync.sync(wd, remote=url) == "no-change"
    assert _g(bare, "rev-parse", "main") == head


def test_git_owned_doc_changed_on_main_is_imported(pg_seeded, remote, tmp_path):
    from trading_algo import pg_store
    url, _ = remote
    _push_from_clone(url, tmp_path, "edit",
                     lambda c: (c / "state" / "permtest_matt.json").write_text('{"p": 0.01}'))
    gitsync.sync(str(tmp_path / "wd"), remote=url)
    assert pg_store.doc_text(pg_store.shared(), "permtest_matt.json") == '{"p": 0.01}'


def test_push_race_redoes_the_cycle_never_forces(pg_seeded, remote, tmp_path, monkeypatch):
    """A commit lands on the remote between our fetch and our push. (Brief name:
    test_push_race_rebases_never_forces; R11-a replaced rebase with redo.)"""
    url, bare = remote
    _bump(555.0)
    real, calls, other = gitsync._git, [], []

    def racing(workdir, *args, **kw):
        calls.append(args)
        if args[0] == "push" and not other:
            other.append(_push_from_clone(
                url, tmp_path, "racer", lambda c: (c / "racer.txt").write_text("x")))
        return real(workdir, *args, **kw)

    monkeypatch.setattr(gitsync, "_git", racing)
    assert gitsync.sync(str(tmp_path / "wd"), remote=url) == "committed"
    assert _g(bare, "merge-base", "--is-ancestor", other[0], "main", check=False) == ""
    subjects = _g(bare, "log", "--format=%s", "main").splitlines()
    assert subjects == [SUBJECT, "racer", "seed"]
    assert sum(a[0] == "push" for a in calls) == 2
    flat = [t for a in calls for t in a]
    assert not any(t.startswith("--force") or t == "-f" or t.startswith("--force-with") for t in flat)
    assert "rebase" not in flat and "pull" not in flat
    assert json.loads(_show(bare, "state/paper_state_full.json"))["cash"] == 555.0


def test_three_failed_pushes_notify_and_raise(pg_seeded, remote, tmp_path, monkeypatch):
    url, bare = remote
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho no >&2\nexit 1\n")
    hook.chmod(0o755)
    _bump(555.0)
    sent, pushes = [], []
    monkeypatch.setattr(gitsync, "notify", lambda *a, **k: sent.append((a, k)))
    real = gitsync._git
    monkeypatch.setattr(gitsync, "_git",
                        lambda w, *a, **k: (pushes.append(a) if a[0] == "push" else None, real(w, *a, **k))[1])
    with pytest.raises(gitsync.GitSyncError):
        gitsync.sync(str(tmp_path / "wd"), remote=url)
    assert len(pushes) == 3
    assert sent and sent[0][0][0] == "worker_gitsync_failed" and sent[0][1]["level"] == "error"


def test_token_never_appears_in_output(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    assert TOKEN in gitsync.remote_url()
    assert TOKEN not in gitsync.redact(gitsync.remote_url())
    sent = []
    monkeypatch.setattr(gitsync, "notify", lambda *a, **k: sent.append((a, k)))

    def boom(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 128, stdout=f"out {TOKEN}",
                                           stderr=f"fatal: unable to access '{gitsync.remote_url()}' {TOKEN}")
    monkeypatch.setattr(gitsync.subprocess, "run", boom)
    with pytest.raises(gitsync.GitSyncError) as ei:
        gitsync.checkout(str(tmp_path / "wd"), gitsync.remote_url())
    cap = capsys.readouterr()
    assert TOKEN not in str(ei.value) and TOKEN not in cap.out + cap.err
    assert TOKEN not in repr(sent)


@pytest.mark.parametrize("wrapped", [False, True], ids=["one-line", "with-line-breaks"])
def test_deploy_key_signs_git_in_over_ssh_and_leaves_nothing_behind(tmp_path, monkeypatch, wrapped):
    key = "-----BEGIN TEST KEY-----\nabc\n-----END TEST KEY-----\n"
    secret = base64.b64encode(key.encode()).decode()
    if wrapped:      # what `base64` prints on Linux
        secret = secret[:20] + "\n" + secret[20:] + "\n"
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv(gitsync.DEPLOY_KEY, secret)
    assert gitsync.remote_url() == f"git@github.com:{gitsync.REPO}.git"   # the key wins over a token
    seen = {}

    def fake(cmd, **kw):
        ssh = shlex.split(kw["env"]["GIT_SSH_COMMAND"])
        path = Path(ssh[ssh.index("-i") + 1])
        hosts = Path(next(a for a in ssh if a.startswith("UserKnownHostsFile=")).split("=", 1)[1])
        seen.update(path=path, text=path.read_text(), mode=path.stat().st_mode & 0o777,
                    hosts=hosts.read_text(), ssh=ssh)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=f"boom {secret}")
    monkeypatch.setattr(gitsync.subprocess, "run", fake)
    with pytest.raises(gitsync.GitSyncError) as ei:
        gitsync._git(str(tmp_path), "fetch")
    assert secret not in str(ei.value)
    assert seen["text"] == key and seen["mode"] == 0o600 and not seen["path"].exists()
    assert seen["hosts"].startswith("github.com ssh-ed25519 ")
    assert "StrictHostKeyChecking=yes" in seen["ssh"] and "IdentitiesOnly=yes" in seen["ssh"]
    assert "ServerAliveInterval=15" in seen["ssh"]     # a stalled connection ends by itself


def test_a_key_left_by_a_killed_run_is_removed_but_a_fresh_one_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(gitsync.tempfile, "tempdir", str(tmp_path))
    old, fresh = tmp_path / "gitsync-ssh-old", tmp_path / "gitsync-ssh-fresh"
    for d in (old, fresh):
        d.mkdir()
        (d / "key").write_text("k")
    hours_ago = time.time() - 7200
    os.utime(old, (hours_ago, hours_ago))
    with gitsync._exclusive(str(tmp_path / "wd")):
        assert not old.exists() and fresh.exists()


def test_a_damaged_deploy_key_is_a_clear_error_that_hides_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv(gitsync.DEPLOY_KEY, "not*base64*at*all")
    with pytest.raises(gitsync.GitSyncError) as ei:
        gitsync._git(str(tmp_path), "status")
    assert gitsync.DEPLOY_KEY in str(ei.value) and "not*base64" not in str(ei.value)


def test_without_a_deploy_key_git_runs_exactly_as_before(tmp_path, monkeypatch):
    monkeypatch.delenv(gitsync.DEPLOY_KEY, raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert gitsync.remote_url() == f"https://github.com/{gitsync.REPO}.git"
    envs = []
    monkeypatch.setattr(gitsync.subprocess, "run", lambda cmd, **kw: (
        envs.append(kw.get("env")), subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""))[1])
    gitsync._git(str(tmp_path), "status")
    assert envs == [None]


def test_sync_refuses_in_trial_mode(monkeypatch, capsys):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    assert gitsync.main(["sync"]) == 2
    assert "WORKER_MODE=live" in capsys.readouterr().err
    monkeypatch.setenv("WORKER_MODE", "trial")
    assert gitsync.main(["sync"]) == 2


def test_committed_db_is_self_contained(pg_seeded, remote, tmp_path):
    """R11-c: the blob in the commit holds the books with no -wal sidecar."""
    from trading_algo import pg_store
    url, bare = remote
    _bump(777.0)
    gitsync.sync(str(tmp_path / "wd"), remote=url)
    names = _g(bare, "ls-tree", "-r", "--name-only", "main")
    assert "-wal" not in names and "-shm" not in names
    for store in state_io.BOOK_STORES:
        f = tmp_path / f"{store}.out"
        f.write_bytes(_show(bare, f"state/{store}"))
        for acct in pg_store.book_accounts(pg_store.shared(), store):
            assert storage.sqlite_load(str(f), acct) == pg_store.book_load(pg_store.shared(), store, acct)


def test_leftover_wal_sidecar_raises(tmp_path):
    db = tmp_path / "paper_books.db"
    storage.sqlite_save(str(db), "full", _book(1.0))
    held = sqlite3.connect(db)          # a live connection keeps the -wal in place
    held.execute("PRAGMA journal_mode=WAL")
    held.execute("BEGIN")
    held.execute("SELECT * FROM books").fetchall()
    try:
        with pytest.raises(gitsync.GitSyncError):
            gitsync.make_self_contained(str(tmp_path))
    finally:
        held.close()


def test_bootstrap_without_replace_keeps_other_books(pg_backend, remote, tmp_path):
    from trading_algo import pg_store
    url, _ = remote
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "extra", json.dumps(_book(1.0)))
    counts = gitsync.bootstrap(str(tmp_path / "wd"), remote=url, replace=False)
    assert counts["books"] == 2
    assert pg_store.book_accounts(conn, "paper_books.db") == ["extra", "full"]
    assert pg_store.book_accounts(conn, "fx_books.db") == ["matt"]


def test_bootstrap_with_replace_drops_other_books(pg_backend, remote, tmp_path):
    from trading_algo import pg_store
    url, _ = remote
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "extra", json.dumps(_book(1.0)))
    gitsync.bootstrap(str(tmp_path / "wd"), remote=url, replace=True)
    assert pg_store.book_accounts(conn, "paper_books.db") == ["full"]


def test_bootstrap_cli_works_in_any_mode(pg_backend, remote, tmp_path, monkeypatch):
    from trading_algo import pg_store
    url, _ = remote
    monkeypatch.delenv("WORKER_MODE", raising=False)
    assert gitsync.main(["bootstrap", "--workdir", str(tmp_path / "wd"), "--remote", url]) == 0
    assert pg_store.book_accounts(pg_store.shared(), "paper_books.db") == ["full"]


# ---- fix round 1 ----

def _save_text(store, account, text):
    from trading_algo import pg_store
    pg_store.book_save(pg_store.shared(), store, account, text)


def test_type_only_change_reaches_the_committed_db(pg_seeded, remote, tmp_path):
    """T11-I1: 100.0 -> 100 and true -> 1 compare equal in Python but are different JSON."""
    url, bare = remote
    wd = str(tmp_path / "wd")
    _save_text("paper_books.db", "full", '{"cash": 100.0, "flag": true}')
    gitsync.sync(wd, remote=url)
    _save_text("paper_books.db", "full", '{"cash": 100, "flag": 1}')
    assert gitsync.sync(wd, remote=url) == "committed"
    f = tmp_path / "t.db"
    f.write_bytes(_show(bare, "state/paper_books.db"))
    got = sqlite3.connect(f).execute("SELECT state FROM books WHERE account='full'").fetchone()[0]
    assert json.loads(got) == {"cash": 100, "flag": 1}
    assert '"flag": 1' in got and '"cash": 100,' in got
    assert '"flag": 1' in _show(bare, "state/paper_state_full.json").decode()


def test_zero_books_refuses_and_commits_nothing(pg_backend, remote, tmp_path, monkeypatch):
    """T11-I2a: an empty/wrong database must never become a commit that blanks the books."""
    url, bare = remote
    head = _g(bare, "rev-parse", "main")
    sent = []
    monkeypatch.setattr(gitsync, "notify", lambda *a, **k: sent.append((a, k)))
    with pytest.raises(gitsync.GitSyncError):
        gitsync.sync(str(tmp_path / "wd"), remote=url)
    assert _g(bare, "rev-parse", "main") == head
    assert sent[0][0][0] == "worker_gitsync_refused" and sent[0][1]["level"] == "error"


def test_orphans_are_reported_once_and_never_deleted(pg_seeded, remote, tmp_path, monkeypatch):
    """T11-I2b: books/docs git holds but Postgres lacks are warned about, kept, and the rest commits."""
    from trading_algo import pg_store
    url, bare = remote
    conn = pg_store.shared()
    conn.execute("DELETE FROM books WHERE store = 'fx_books.db' AND account = 'matt'")
    conn.execute("DELETE FROM docs WHERE key = 'champions_matt.json'")
    _bump(555.0)
    sent = []
    monkeypatch.setattr(gitsync, "notify", lambda *a, **k: sent.append((a, k)))
    assert gitsync.sync(str(tmp_path / "wd"), remote=url) == "committed"
    orphan = [s for s in sent if s[0][0] == "worker_gitsync_orphans"]
    assert len(orphan) == 1 and orphan[0][1]["level"] == "warning"
    assert "fx_books.db book 'matt'" in orphan[0][0][1] and "champions_matt.json" in orphan[0][0][1]
    names = _g(bare, "ls-tree", "-r", "--name-only", "main")
    assert "state/fx_state_matt.json" in names and "state/champions_matt.json" in names
    f = tmp_path / "fx.db"
    f.write_bytes(_show(bare, "state/fx_books.db"))
    assert storage.sqlite_load(str(f), "matt") is not None
    assert json.loads(_show(bare, "state/paper_state_full.json"))["cash"] == 555.0


def test_stale_git_lock_self_heals_by_reclone(pg_seeded, remote, tmp_path):
    """T11-m2: a lock left by a killed git process must not wedge every later night."""
    url, bare = remote
    wd = tmp_path / "wd"
    gitsync.sync(str(wd), remote=url)
    (wd / ".git" / "index.lock").write_text("")
    _bump(321.0)
    assert gitsync.sync(str(wd), remote=url) == "committed"
    assert json.loads(_show(bare, "state/paper_state_full.json"))["cash"] == 321.0


# ---- fix round 2 ----

def test_checkout_refuses_a_directory_gitsync_did_not_create(tmp_path):
    """T11-r2a: a real repo passed as --workdir must come out byte-for-byte untouched."""
    repo = tmp_path / "scratch"
    repo.mkdir()
    _g(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one")
    _g(repo, "add", "-A"); _g(repo, "commit", "-q", "-m", "c1")
    _g(repo, "branch", "feature")
    (repo / "a.txt").write_text("edited, unstaged")
    (repo / "untracked.txt").write_text("keep me")

    def snap():
        return (_g(repo, "rev-parse", "HEAD"), _g(repo, "branch", "--list"),
                _g(repo, "status", "--porcelain"), (repo / "a.txt").read_text(),
                (repo / "untracked.txt").read_text())
    before = snap()
    with pytest.raises(gitsync.GitSyncError, match="not a gitsync working copy"):
        gitsync.checkout(str(repo), "file:///nonexistent")
    assert snap() == before


def test_self_heal_leaves_a_trace_of_the_first_error(pg_seeded, remote, tmp_path, capsys):
    url, _ = remote
    wd = tmp_path / "wd"
    gitsync.sync(str(wd), remote=url)
    (wd / ".git" / "index.lock").write_text("")
    _bump(11.0)
    capsys.readouterr()
    gitsync.sync(str(wd), remote=url)
    assert "index.lock" in capsys.readouterr().out


def test_second_gitsync_fails_fast_while_one_holds_the_lock(pg_seeded, remote, tmp_path, monkeypatch, capsys):
    import fcntl
    url, bare = remote
    wd = str(tmp_path / "wd")
    head = _g(bare, "rev-parse", "main")
    _bump(5.0)
    with open(wd + ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(gitsync.GitSyncError, match="another gitsync is already running"):
            gitsync.sync(wd, remote=url)
        with pytest.raises(gitsync.GitSyncError, match="another gitsync is already running"):
            gitsync.bootstrap(wd, remote=url, replace=False)
        monkeypatch.setenv("WORKER_MODE", "live")
        assert gitsync.main(["sync", "--workdir", wd, "--remote", url]) == 1
        assert "another gitsync is already running" in capsys.readouterr().err
    assert _g(bare, "rev-parse", "main") == head
    assert gitsync.sync(wd, remote=url) == "committed"   # released: works again


def test_row_only_orphan_is_reported(pg_seeded, remote, tmp_path, monkeypatch):
    """A book present only as a SQLite row in the checkout (no JSON mirror)."""
    url, bare = remote

    def add_ghost(c):
        db = c / "state" / "paper_books.db"
        storage.sqlite_save(str(db), "ghost", _book(1.0))
        gitsync.make_self_contained(str(c / "state"))
    _push_from_clone(url, tmp_path, "ghostly", add_ghost)
    _bump(6.0)
    sent = []
    monkeypatch.setattr(gitsync, "notify", lambda *a, **k: sent.append((a, k)))
    gitsync.sync(str(tmp_path / "wd"), remote=url)
    orphan = [s for s in sent if s[0][0] == "worker_gitsync_orphans"]
    assert len(orphan) == 1 and "paper_books.db book 'ghost'" in orphan[0][0][1]
    f = tmp_path / "p.db"; f.write_bytes(_show(bare, "state/paper_books.db"))
    assert storage.sqlite_load(str(f), "ghost") is not None
