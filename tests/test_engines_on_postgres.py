"""The two engines save and load books through the storage backend switch.

With DATABASE_URL set, nothing under the state directory is read or written
(spec AC4); file mode is unchanged.
"""
import json
import os

import pytest

from trading_algo import paper_trade, storage
from trading_algo.forex import fx_book


def test_postgres_cycle_touches_no_state_files(pg_backend, tmp_path, monkeypatch, paper_cycle):
    ro = tmp_path / "state"
    ro.mkdir()
    ro.chmod(0o555)                      # read-only and empty
    try:
        monkeypatch.setattr(paper_trade, "STATE_DIR", str(ro))
        monkeypatch.setattr(fx_book, "STATE_DIR", str(ro))
        monkeypatch.setenv("FX_STATE_DIR", str(ro))
        paper_trade.init_account("full", 100000.0, synthetic=True)
        paper_cycle("full", sessions=2)
        fx_book.init_account("matt", 10000.0, "balanced")
        fx_book.run_once("matt", synthetic=True)
        assert list(ro.iterdir()) == []
        assert storage.db_accounts(paper_trade._db_path()) == ["full"]
        assert "matt" in fx_book.list_accounts()
    finally:
        ro.chmod(0o755)


def _valid_book(tmp_path, monkeypatch):
    """A real valid equity book, built by init in FILE mode in a scratch dir."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(scratch))
    paper_trade.init_account("full", 100000.0, synthetic=True)
    return paper_trade.load_state("full")


def test_postgres_load_ignores_a_stale_json_book(pg_backend, tmp_path, monkeypatch):
    url = os.environ["DATABASE_URL"]
    book = _valid_book(tmp_path, monkeypatch)
    monkeypatch.setenv("DATABASE_URL", url)
    state_dir = pg_backend / "pgstate"
    state_dir.mkdir()
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(state_dir))
    storage.db_save(paper_trade._db_path(), "full", book)
    (state_dir / "paper_state_full.json").write_text(json.dumps({**book, "initial_capital_base": -1}))
    assert paper_trade.load_state("full")["initial_capital_base"] == book["initial_capital_base"]


def test_missing_account_still_says_run_init(pg_backend, monkeypatch):
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(pg_backend))
    with pytest.raises(SystemExit, match="--init"):
        paper_trade.load_state("nobody")
