"""State documents (rosters, swarm logs, backtest caches, permtest reports) go
through the storage switch: files unchanged in file mode, `docs` table on Postgres."""
import json
import random

import pytest

from trading_algo import storage
from trading_algo.dashboard import backtest_store
from trading_algo.forex import champions, evolve, fx_book, genome as gm, permtest
from trading_algo.forex import run_backtest as fxbt
from trading_algo import paper_trade


def _assert_location(state, path, owner):
    """Postgres: the doc is in the docs table and NO file was written; files: the file exists."""
    import os
    if storage.using_postgres():
        pg = pytest.importorskip("trading_algo.pg_store")
        key = os.path.basename(path)
        assert pg.doc_get(pg.shared(), key) is not None
        assert storage.doc_owner(key) == owner
        assert not os.path.exists(path)
    else:
        assert os.path.exists(path)


@pytest.fixture
def state(backend, monkeypatch):
    monkeypatch.setattr(fx_book, "STATE_DIR", backend)
    monkeypatch.setattr(paper_trade, "STATE_DIR", backend)
    monkeypatch.setattr(champions, "STATE_DIR", None)
    monkeypatch.setattr(evolve, "STATE_DIR", None)
    monkeypatch.setattr(permtest, "STATE_DIR", None)
    return backend


def test_champion_roster_round_trip(state):
    rng = random.Random(3)
    roster = [gm.random_genome(rng) for _ in range(2)]
    champions.save_roster("matt", roster, meta={"pbo": 0.1})
    _assert_location(state, champions.champions_path("matt"), "worker")
    assert [evolve._dna(g) for g in champions.load_roster("matt")] == \
        [evolve._dna(g) for g in roster]
    assert champions.load_roster("nobody") == []


def test_swarm_log_round_trip(state):
    log = evolve.EvolutionLog(generations=[{"gen": 0}], n_trials=7,
                              finalists=["a"], holdout_frac=0.3)
    evolve.write_log("matt", log)
    _assert_location(state, evolve.swarm_log_path("matt"), "worker")
    assert evolve.read_log("matt").to_dict() == log.to_dict()
    assert evolve.read_log("nobody") is None


def test_fx_backtest_cache_is_read_by_dashboard(state):
    path = fxbt._cache_path("matt")
    assert fxbt._write_cache("matt", {"total_return": 0.1}, None) == path
    _assert_location(state, path, "worker")
    got = backtest_store.load_backtest("fx", "matt")
    assert got["available"] is True and got["total_return"] == 0.1
    assert backtest_store.load_backtest("fx", "nobody") == {
        "available": False, "kind": "fx"}


def test_permtest_report_import_then_load(pg_backend, monkeypatch):
    monkeypatch.setattr(fx_book, "STATE_DIR", str(pg_backend))
    monkeypatch.setattr(permtest, "STATE_DIR", None)
    storage.write_doc(permtest.report_path("matt"), {"p_value": 0.2},
                      allow_git_owned=True)
    assert permtest.load_report("matt") == {"p_value": 0.2}


def test_permtest_write_refused_on_postgres(pg_backend, monkeypatch):
    monkeypatch.setattr(fx_book, "STATE_DIR", str(pg_backend))
    monkeypatch.setattr(permtest, "STATE_DIR", None)
    with pytest.raises(storage.GitOwnedDocError):
        permtest.write_report("matt", {"p_value": 0.2})


def test_backtest_store_equity_write_refused_on_postgres(pg_backend, monkeypatch):
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(pg_backend))
    with pytest.raises(storage.GitOwnedDocError):
        backtest_store._write_cache({"x": 1}, None)


# --- file mode: bytes unchanged -------------------------------------------------

def test_file_mode_bytes_unchanged_for_permtest(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    sub = tmp_path / "newdir"          # write_report creates the directory
    monkeypatch.setattr(permtest, "STATE_DIR", str(sub))
    result = {"p_value": 0.2, "b": [1, 2], "a": {"z": 1, "y": 2}}
    path = permtest.write_report("matt", result)
    assert path == str(sub / "permtest_matt.json")
    assert open(path).read() == json.dumps(result, indent=2, sort_keys=True)


def test_file_mode_bytes_unchanged_for_fx_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(fx_book, "STATE_DIR", str(tmp_path))
    payload = {"kind": "fx", "total_return": 0.1, "curve": [[1, 2.5]]}
    path = fxbt._write_cache("matt", payload, None)
    assert path == fxbt._cache_path("matt")
    assert open(path).read() == json.dumps(payload)
    out = str(tmp_path / "custom.json")
    assert fxbt._write_cache("matt", payload, out) == out
    assert open(out).read() == json.dumps(payload)


def test_file_mode_bytes_unchanged_for_equity_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(tmp_path))
    payload = {"a": 1, "curve": [[1, 2.5]]}
    path = backtest_store._write_cache(payload, None)
    assert open(path).read() == json.dumps(payload)
    out = str(tmp_path / "x.json")
    assert backtest_store._write_cache(payload, out) == out
    assert open(out).read() == json.dumps(payload)


# --- Postgres: --out is a plain file, the default path is a doc row -------------

def test_fx_out_is_plain_file_default_is_doc_on_postgres(pg_backend, tmp_path, monkeypatch):
    import os
    pg = pytest.importorskip("trading_algo.pg_store")
    monkeypatch.setattr(fx_book, "STATE_DIR", str(pg_backend))
    out = str(tmp_path / "custom_fx.json")
    fxbt._write_cache("matt", {"a": 1}, out)
    assert os.path.exists(out)
    assert pg.doc_get(pg.shared(), "custom_fx.json") is None
    assert pg.doc_get(pg.shared(), "fx_backtest_matt.json") is None
    path = fxbt._write_cache("matt", {"a": 2}, None)
    assert pg.doc_get(pg.shared(), "fx_backtest_matt.json") == {"a": 2}
    assert not os.path.exists(path)


def test_equity_out_is_plain_file_on_postgres(pg_backend, tmp_path, monkeypatch):
    import os
    pg = pytest.importorskip("trading_algo.pg_store")
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(pg_backend))
    out = str(tmp_path / "eq_out.json")
    assert backtest_store._write_cache({"a": 1}, out) == out
    assert os.path.exists(out)
    assert pg.doc_get(pg.shared(), "eq_out.json") is None
    assert pg.doc_get(pg.shared(), "backtest_equity.json") is None
