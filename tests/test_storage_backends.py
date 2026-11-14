"""storage.py's backend switch: Postgres when DATABASE_URL is set, else SQLite + files."""
import json
import os
import threading
import time

import pytest

from trading_algo import storage


def test_book_round_trip_keeps_key_order(backend):
    s = {"z": 1, "a": {"y": 2, "b": 3}, "equity_history": [["2026-11-13", 100.0]]}
    storage.db_save(os.path.join(backend, "paper_books.db"), "full", s)
    got = storage.db_load(os.path.join(backend, "paper_books.db"), "full")
    assert got == s and list(got) == ["z", "a", "equity_history"]


def test_accounts_are_per_store(backend):
    storage.db_save(os.path.join(backend, "paper_books.db"), "full", {})
    assert storage.db_accounts(os.path.join(backend, "fx_books.db")) == []
    assert storage.db_has(os.path.join(backend, "paper_books.db"), "full")


def test_db_accounts_order_matches_code_point_order(backend):
    path = os.path.join(backend, "paper_books.db")
    names = ["b_x", "bX", "a", "B"]
    for n in names:
        storage.db_save(path, n, {})
    assert storage.db_accounts(path) == sorted(names)


def test_doc_round_trip_and_missing_is_none(backend):
    p = os.path.join(backend, "champions_matt.json")
    assert storage.read_doc(p) is None
    storage.write_doc(p, {"roster": []})
    assert storage.read_doc(p) == {"roster": []}


def test_corrupt_file_raises_but_missing_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    p = tmp_path / "bad.json"
    p.write_text("{not json")
    with pytest.raises(json.JSONDecodeError):
        storage.read_doc(str(p))
    with pytest.raises(json.JSONDecodeError):
        storage.read_mirror(str(p))
    assert storage.read_doc(str(tmp_path / "nope.json")) is None
    assert storage.read_mirror(str(tmp_path / "nope.json")) is None


def test_write_doc_default_bytes_match_atomic_write_json(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    obj = {"b": 1, "a": [1.5, {"c": None}]}
    p = tmp_path / "x.json"
    storage.write_doc(str(p), obj)
    assert p.read_text() == json.dumps(obj, indent=2, allow_nan=False)
    q = tmp_path / "y.json"
    storage.atomic_write_json(str(q), obj)
    assert q.read_text() == json.dumps(obj, indent=2, allow_nan=False)
    assert not (tmp_path / "x.json.tmp").exists()


def test_write_doc_honours_dumps_kwargs_in_file_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    p = tmp_path / "x.json"
    storage.write_doc(str(p), {"b": 1, "a": 2}, sort_keys=True)
    assert p.read_text() == json.dumps({"b": 1, "a": 2}, sort_keys=True)


def test_postgres_refuses_worker_write_to_git_owned_doc(pg_backend):
    with pytest.raises(storage.GitOwnedDocError, match="owned by git"):
        storage.write_doc(os.path.join(pg_backend, "permtest_matt.json"), {"p": 0.5})
    storage.write_doc(os.path.join(pg_backend, "permtest_matt.json"), {"p": 0.5},
                      allow_git_owned=True)


def test_doc_owner():
    assert storage.doc_owner("backtest_equity.json") == "git"
    assert storage.doc_owner("permtest_matt.json") == "git"
    assert storage.doc_owner("champions_matt.json") == "worker"


def test_postgres_nan_raises_naming_the_target(pg_backend):
    with pytest.raises(ValueError, match="champions_matt.json"):
        storage.write_doc(os.path.join(pg_backend, "champions_matt.json"),
                          {"x": float("nan")}, sort_keys=True)
    with pytest.raises(ValueError, match="full"):
        storage.db_save(os.path.join(pg_backend, "paper_books.db"), "full",
                        {"x": float("inf")})


def test_mirror_is_noop_on_postgres(pg_backend):
    p = os.path.join(pg_backend, "paper_state_full.json")
    with open(p, "w") as f:
        f.write('{"stale": true}')
    storage.write_mirror(os.path.join(pg_backend, "paper_state_new.json"), {"x": 1})
    assert not os.path.exists(os.path.join(pg_backend, "paper_state_new.json"))
    assert storage.read_mirror(p) is None
    assert storage.mirror_names(pg_backend, "paper_state_") == []


def test_mirror_writes_files_on_sqlite(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    storage.write_mirror(str(tmp_path / "paper_state_full.json"), {"x": 1})
    assert storage.read_mirror(str(tmp_path / "paper_state_full.json")) == {"x": 1}
    assert storage.mirror_names(str(tmp_path), "paper_state_") == ["full"]
    assert storage.mirror_names(str(tmp_path / "missing"), "paper_state_") == []


def test_using_postgres_follows_env(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert storage.using_postgres() is False
    monkeypatch.setenv("DATABASE_URL", "")
    assert storage.using_postgres() is False
    monkeypatch.setenv("DATABASE_URL", "postgresql://x")
    assert storage.using_postgres() is True


def test_account_lock_is_exclusive_on_postgres(pg_backend):
    held = threading.Event()
    times: dict[str, float] = {}

    def holder():
        with storage.account_lock("full"):
            held.set()
            time.sleep(0.5)
            times["released"] = time.monotonic()

    def waiter():
        held.wait(timeout=10)
        with storage.account_lock("full"):
            times["acquired"] = time.monotonic()

    a = threading.Thread(target=holder, daemon=True)
    b = threading.Thread(target=waiter, daemon=True)
    a.start()
    b.start()
    a.join(timeout=15)
    b.join(timeout=15)
    assert not a.is_alive() and not b.is_alive()
    assert times["acquired"] >= times["released"]


def test_mirror_names_unreadable_dir_raises(tmp_path, monkeypatch):
    import os
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read anything")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    d = tmp_path / "locked"
    d.mkdir()
    d.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            storage.mirror_names(str(d), "paper_state_")
    finally:
        d.chmod(0o755)
