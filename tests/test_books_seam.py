"""One reader seam: the website and the audit see Postgres, never stale files."""
import json
import os

import pytest

from trading_algo import books, storage, verify
from trading_algo import paper_trade
from trading_algo.dashboard import overview, registry
from trading_algo.forex import fx_book


def _point(monkeypatch, directory):
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(directory))
    monkeypatch.setattr(fx_book, "STATE_DIR", str(directory))


def _equity(initial=1000.0):
    return {"initial_capital": initial, "regions": {}, "equity_history": []}


def _fx(initial=500.0):
    return {"initial_capital": initial, "equity_history": []}


def test_registry_ignores_stale_json_in_postgres_mode(pg_backend, monkeypatch):
    _point(monkeypatch, pg_backend)
    for name, cap in (("full", 2000.0), ("small", 1000.0)):
        storage.db_save(paper_trade._db_path(), name, _equity(cap))
    storage.db_save(fx_book._db_path(), "matt", _fx())
    (pg_backend / "paper_state_old.json").write_text(json.dumps(_equity()))
    (pg_backend / "fx_state_ghost.json").write_text(json.dumps(_fx()))
    accounts = [e["account"] for e in registry.discover_accounts()]
    assert set(accounts) == {"full", "small", "matt"}


def test_verify_discover_reads_postgres(pg_backend, monkeypatch):
    _point(monkeypatch, pg_backend)
    storage.db_save(paper_trade._db_path(), "full", _equity())
    storage.db_save(fx_book._db_path(), "matt", _fx())
    (pg_backend / "paper_state_old.json").write_text(json.dumps(_equity()))
    assert {(k, a) for k, a, _ in verify.discover()} == {("equity", "full"), ("fx", "matt")}


def test_overview_loads_from_postgres(pg_backend, monkeypatch):
    _point(monkeypatch, pg_backend)
    book = _equity(1234.0)
    storage.db_save(paper_trade._db_path(), "full", book)
    assert overview._load({"kind": "equity", "account": "full"}) == book
    assert overview._load({"kind": "equity", "account": "nope"}) is None


def test_file_mode_names_match_todays_glob(tmp_path, monkeypatch):
    _point(monkeypatch, tmp_path)
    for n in ("a", "b"):
        (tmp_path / f"paper_state_{n}.json").write_text(json.dumps(_equity()))
    storage.db_save(paper_trade._db_path(), "c", _equity())   # SQLite row, no JSON
    assert books.names("equity") == ["a", "b"]
    assert books.names("fx") == []


def test_exists_in_both_backends(backend, monkeypatch):
    _point(monkeypatch, backend)
    assert not books.exists("equity", "full")
    assert not books.exists("fx", "matt")
    if storage.using_postgres():
        storage.db_save(paper_trade._db_path(), "full", _equity())
        storage.db_save(fx_book._db_path(), "matt", _fx())
    else:
        with open(paper_trade._state_file("full"), "w") as f:
            json.dump(_equity(), f)
        with open(fx_book._state_file("matt"), "w") as f:
            json.dump(_fx(), f)
    assert books.exists("equity", "full")
    assert books.exists("fx", "matt")
    assert not books.exists("equity", "matt")


def test_peek_keeps_last_good_copy_on_torn_read(tmp_path, monkeypatch):
    _point(monkeypatch, tmp_path)
    p = paper_trade._state_file("a")
    with open(p, "w") as f:
        json.dump(_equity(7.0), f)
    assert books.peek("equity", "a")["initial_capital"] == 7.0
    with open(p, "w") as f:
        f.write("{torn")
    os.utime(p, (os.stat(p).st_atime, os.stat(p).st_mtime + 5))
    assert books.peek("equity", "a")["initial_capital"] == 7.0


def test_read_errors_by_mode(tmp_path, monkeypatch, pg_backend):
    _point(monkeypatch, pg_backend)
    with pytest.raises(KeyError):
        books.read("equity", "missing")
