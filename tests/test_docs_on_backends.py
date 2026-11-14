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
    assert [evolve._dna(g) for g in champions.load_roster("matt")] == \
        [evolve._dna(g) for g in roster]
    assert champions.load_roster("nobody") == []


def test_swarm_log_round_trip(state):
    log = evolve.EvolutionLog(generations=[{"gen": 0}], n_trials=7,
                              finalists=["a"], holdout_frac=0.3)
    evolve.write_log("matt", log)
    assert evolve.read_log("matt").to_dict() == log.to_dict()
    assert evolve.read_log("nobody") is None


def test_fx_backtest_cache_is_read_by_dashboard(state):
    path = fxbt._cache_path("matt")
    fxbt._write_cache(path, {"total_return": 0.1}, plain_file=False)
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
        storage.write_doc(backtest_store._cache_path(), {"x": 1}, indent=None)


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
    path = fxbt._cache_path("matt")
    fxbt._write_cache(path, payload, plain_file=False)
    assert open(path).read() == json.dumps(payload)
    out = str(tmp_path / "custom.json")
    fxbt._write_cache(out, payload, plain_file=True)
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
