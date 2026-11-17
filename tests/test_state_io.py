"""state_io: the two-way conversion between a state/ directory and Postgres."""
import json
import shutil
from pathlib import Path

import pytest

from trading_algo import state_io, storage

REPO = Path(__file__).resolve().parents[1]


def _book(cash, **extra):
    return {"cash": cash, "positions": {}, **extra}


def _make_src(root: Path, *, git_doc=True) -> Path:
    """A small synthetic state dir: one equity + one fx book (SQLite row for one,
    JSON mirror only for the other), worker docs with odd spacing, a git doc."""
    root.mkdir(parents=True, exist_ok=True)
    storage.sqlite_save(str(root / "paper_books.db"), "full", _book(100.5, n=1))
    storage.atomic_write_json(str(root / "paper_state_full.json"), _book(100.5, n=1))
    storage.atomic_write_json(str(root / "fx_state_matt.json"), _book(7.0))   # mirror only
    (root / "champions_matt.json").write_text('{ "b":1,\n "a" : [1, 2.50] }\n')
    (root / "swarm_log_matt.json").write_text('[]')
    if git_doc:
        (root / "permtest_matt.json").write_text('{"p": 0.5}')
        (root / "backtest_equity.json").write_text('{"s": 1}')
    return root


def _pg_snapshot():
    from trading_algo import pg_store
    conn = pg_store.shared()
    return {
        "books": conn.execute("SELECT store, account, state::text FROM books ORDER BY 1,2").fetchall(),
        "docs": conn.execute("SELECT key, owner, body::text FROM docs ORDER BY 1").fetchall(),
        "runs": conn.execute("SELECT job, slot FROM job_runs ORDER BY id").fetchall(),
    }


def test_round_trip_of_the_real_state_dir(pg_backend, tmp_path):            # AC3
    src = tmp_path / "src"
    shutil.copytree(REPO / "state", src,
                    ignore=shutil.ignore_patterns("archive", "manifests", "*.lock", "*.jsonl"))
    counts = state_io.import_dir(str(src))
    assert counts["books"] >= 1
    dst = tmp_path / "dst"; dst.mkdir(); state_io.export_dir(str(dst))
    assert state_io.compare(str(src), str(dst)) == []
    for store, prefix in state_io.BOOK_STORES.items():
        for acct in storage.sqlite_accounts(str(src / store)):
            assert storage.sqlite_load(str(dst / store), acct) == json.load(open(dst / f"{prefix}{acct}.json"))
            # Today's writer produced the source mirror, so export must reproduce its bytes.
            assert (dst / f"{prefix}{acct}.json").read_bytes() == (src / f"{prefix}{acct}.json").read_bytes()
    for f in src.glob("*.json"):
        if state_io._is_book_mirror(f.name) or storage.doc_owner(f.name) == "git":
            continue
        assert (dst / f.name).read_bytes() == f.read_bytes(), f.name   # worker docs byte-identical


def test_worker_docs_come_back_byte_identical(pg_backend, tmp_path):
    src = _make_src(tmp_path / "src")
    state_io.import_dir(str(src))
    dst = tmp_path / "dst"; state_io.export_dir(str(dst))
    for name in ("champions_matt.json", "swarm_log_matt.json"):
        assert (dst / name).read_bytes() == (src / name).read_bytes()
    assert (dst / "paper_state_full.json").read_bytes() == (src / "paper_state_full.json").read_bytes()
    assert json.loads((dst / "fx_state_matt.json").read_text()) == _book(7.0)
    assert storage.sqlite_load(str(dst / "fx_books.db"), "matt") == _book(7.0)


def test_crlf_document_is_byte_identical(pg_backend, tmp_path):
    src = tmp_path / "src"; src.mkdir()
    (src / "roster_x.json").write_bytes(b'{"a": 1,\r\n "b": 2}\r\n')
    state_io.import_dir(str(src))
    dst = tmp_path / "dst"; state_io.export_dir(str(dst))
    assert (dst / "roster_x.json").read_bytes() == b'{"a": 1,\r\n "b": 2}\r\n'


def test_import_takes_sqlite_row_over_mirror(pg_backend, tmp_path):
    src = _make_src(tmp_path / "src")
    storage.atomic_write_json(str(src / "paper_state_full.json"), _book(1.0))   # stale mirror
    state_io.import_dir(str(src))
    assert storage.db_load("paper_books.db", "full") == _book(100.5, n=1)


def test_export_never_writes_git_owned_docs(pg_backend, tmp_path):
    src = _make_src(tmp_path / "src")
    state_io.import_dir(str(src))
    from trading_algo import pg_store
    assert pg_store.doc_keys(pg_store.shared(), owner="git") == ["backtest_equity.json", "permtest_matt.json"]
    dst = tmp_path / "dst"; state_io.export_dir(str(dst))
    assert not (dst / "permtest_matt.json").exists()
    assert not (dst / "backtest_equity.json").exists()
    assert (dst / "champions_matt.json").exists()


def test_export_writes_job_runs_as_ordered_iso_list(pg_backend, tmp_path):
    from trading_algo import pg_store
    conn = pg_store.shared()
    conn.execute("INSERT INTO job_runs (job, slot, status, log) VALUES ('b', '2026-01-02T00:00:00Z', 'ok', 'x')")
    conn.execute("INSERT INTO job_runs (job, slot) VALUES ('a', '2026-01-01T00:00:00Z')")
    dst = tmp_path / "dst"; state_io.export_dir(str(dst))
    rows = json.loads((dst / "job_runs.json").read_text())
    assert [r["job"] for r in rows] == ["b", "a"]                    # by id, not job name
    assert rows[0]["slot"].startswith("2026-01-02T00:00:00")
    assert rows[0]["finished_at"] is None and rows[0]["manual"] is False
    assert set(rows[0]) == {"id", "job", "slot", "started_at", "finished_at",
                            "status", "verdict", "manual"}
    assert all("log" not in r for r in rows)
    assert (dst / "job_runs.json").read_text().startswith("[\n  {")   # indent=2


def test_export_overwrites_what_it_writes_and_deletes_nothing(pg_backend, tmp_path):
    src = _make_src(tmp_path / "src")
    state_io.import_dir(str(src))
    dst = tmp_path / "dst"; dst.mkdir()
    (dst / "keep_me.json").write_text("{}")
    (dst / "champions_matt.json").write_text("stale")
    state_io.export_dir(str(dst))
    assert (dst / "keep_me.json").read_text() == "{}"
    assert (dst / "champions_matt.json").read_bytes() == (src / "champions_matt.json").read_bytes()


def test_replace_clears_books_docs_and_runs(pg_backend, tmp_path):
    from trading_algo import pg_store
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "old", "{}")
    pg_store.doc_put(conn, "old.json", "{}", owner="worker")
    conn.execute("INSERT INTO job_runs (job, slot) VALUES ('j', now())")
    src = _make_src(tmp_path / "src")
    state_io.import_dir(str(src), replace=True)
    assert pg_store.book_accounts(conn, "paper_books.db") == ["full"]
    assert "old.json" not in pg_store.doc_keys(conn)
    assert conn.execute("SELECT count(*) FROM job_runs").fetchone()[0] == 0


def test_without_replace_existing_rows_survive(pg_backend, tmp_path):
    from trading_algo import pg_store
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "old", "{}")
    state_io.import_dir(str(_make_src(tmp_path / "src")))
    assert pg_store.book_accounts(conn, "paper_books.db") == ["full", "old"]


def test_git_owned_only_leaves_books_alone(pg_backend, tmp_path):
    from trading_algo import pg_store
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "full", '{"cash": 1}')
    counts = state_io.import_dir(str(_make_src(tmp_path / "src")), git_owned_only=True)
    assert counts == {"books": 0, "docs": 2}
    assert pg_store.book_load(conn, "paper_books.db", "full") == {"cash": 1}
    assert pg_store.book_accounts(conn, "fx_books.db") == []
    assert pg_store.doc_keys(conn) == ["backtest_equity.json", "permtest_matt.json"]


def test_git_owned_only_with_replace_is_refused(pg_backend, tmp_path):
    with pytest.raises(SystemExit):
        state_io.import_dir(str(_make_src(tmp_path / "src")), replace=True, git_owned_only=True)


def test_import_refuses_without_postgres(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit):
        state_io.import_dir(str(tmp_path))


def test_import_migrates_a_fresh_database(pg_url, monkeypatch, tmp_path):
    from trading_algo import pg_store
    monkeypatch.setenv("DATABASE_URL", pg_url)
    pg_store.reset_shared()
    try:
        state_io.import_dir(str(_make_src(tmp_path / "src")))      # no migrate() beforehand
        assert pg_store.book_accounts(pg_store.shared(), "paper_books.db") == ["full"]
    finally:
        pg_store.reset_shared()


def test_import_rejects_nan_naming_the_file(pg_backend, tmp_path):
    src = tmp_path / "src"; src.mkdir()
    (src / "bad_nan.json").write_text('{"x": NaN}')
    with pytest.raises(ValueError, match="bad_nan.json"):
        state_io.import_dir(str(src))


def test_import_rejects_corrupt_json_naming_the_file(pg_backend, tmp_path):
    src = tmp_path / "src"; src.mkdir()
    (src / "broken.json").write_text('{"x": ')
    with pytest.raises(ValueError, match="broken.json"):
        state_io.import_dir(str(src))


@pytest.mark.parametrize("replace", [False, True])
def test_failed_import_leaves_postgres_unchanged(pg_backend, tmp_path, replace):
    from trading_algo import pg_store
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "old", '{"cash": 9}')
    pg_store.doc_put(conn, "old.json", '{"k": 1}', owner="worker")
    conn.execute("INSERT INTO job_runs (job, slot) VALUES ('j', now())")
    before = _pg_snapshot()
    src = _make_src(tmp_path / "src")
    (src / "zz_corrupt.json").write_text("{nope")          # sorts after the valid docs
    with pytest.raises(ValueError, match="zz_corrupt.json"):
        state_io.import_dir(str(src), replace=replace)
    assert _pg_snapshot() == before


def test_import_writes_books_on_its_own_connection_not_shared(pg_backend, tmp_path, monkeypatch):
    from trading_algo import pg_store
    conn = pg_store.shared()
    calls = []

    def broken():
        calls.append(1)
        if len(calls) > 1:   # import_dir takes its one connection, then must never ask again
            raise AssertionError("import_dir went back to shared() for a write")
        return conn
    monkeypatch.setattr(pg_store, "shared", broken)
    src = _make_src(tmp_path / "src")
    out = state_io.import_dir(str(src))
    assert out["books"] >= 1 and len(calls) == 1
    assert pg_store.book_load(conn, "paper_books.db", "full") is not None


def test_ignores_subdirs_locks_jsonl_and_job_runs(pg_backend, tmp_path):
    from trading_algo import pg_store
    src = _make_src(tmp_path / "src")
    (src / "archive").mkdir(); (src / "archive" / "old.json").write_text("{}")
    (src / "full.lock").write_text(""); (src / "ledger.jsonl").write_text("{}\n")
    (src / "job_runs.json").write_text("[]")
    state_io.import_dir(str(src))
    keys = pg_store.doc_keys(pg_store.shared())
    assert keys == ["backtest_equity.json", "champions_matt.json", "permtest_matt.json",
                    "swarm_log_matt.json"]


def test_compare_reports_a_changed_book(tmp_path):
    a = _make_src(tmp_path / "a"); b = _make_src(tmp_path / "b")
    storage.sqlite_save(str(b / "paper_books.db"), "full", _book(999.0, n=1))
    diffs = state_io.compare(str(a), str(b))
    assert len(diffs) == 1
    assert "book" in diffs[0] and "full" in diffs[0] and "'cash'" in diffs[0]


def test_compare_equal_and_ignores_job_runs_and_git_docs(tmp_path):
    a = _make_src(tmp_path / "a"); b = _make_src(tmp_path / "b")
    (a / "job_runs.json").write_text("[1]"); (b / "job_runs.json").write_text("[2]")
    (b / "permtest_matt.json").write_text('{"p": 0.9}')
    assert state_io.compare(str(a), str(b)) == []


def test_compare_uses_sqlite_row_before_mirror(tmp_path):
    a = _make_src(tmp_path / "a"); b = _make_src(tmp_path / "b")
    storage.atomic_write_json(str(b / "paper_state_full.json"), _book(1.0))   # stale mirror
    assert state_io.compare(str(a), str(b)) == []


def test_compare_reports_missing_and_changed_docs(tmp_path):
    a = _make_src(tmp_path / "a"); b = _make_src(tmp_path / "b")
    (b / "swarm_log_matt.json").unlink()
    (b / "champions_matt.json").write_text('{"b": 2}')
    (b / "fx_state_matt.json").unlink()
    diffs = state_io.compare(str(a), str(b))
    assert len(diffs) == 3
    assert any("doc swarm_log_matt.json" in d and "missing" in d for d in diffs)
    assert any("doc champions_matt.json" in d for d in diffs)
    assert any("book fx_books.db/matt" in d and "missing" in d for d in diffs)


def test_compare_works_with_database_url_set(pg_backend, tmp_path):
    a = _make_src(tmp_path / "a"); b = _make_src(tmp_path / "b")
    assert state_io.compare(str(a), str(b)) == []


def test_cli_main(pg_backend, tmp_path, capsys):
    a = _make_src(tmp_path / "a")
    assert state_io.main(["import", "--from", str(a), "--replace"]) == 0
    b = tmp_path / "b"
    assert state_io.main(["export", "--to", str(b)]) == 0
    assert state_io.main(["compare", str(a), str(b)]) == 0
    storage.sqlite_save(str(b / "paper_books.db"), "full", _book(1.0))
    capsys.readouterr()
    assert state_io.main(["compare", str(a), str(b)]) == 1
    assert "'cash'" in capsys.readouterr().out


def test_export_is_one_consistent_snapshot(pg_backend, tmp_path, monkeypatch):
    """R11-b: a book saved by ANOTHER connection after the export's snapshot began
    is absent from that export (REPEATABLE READ) and present in the next one."""
    from trading_algo import pg_store
    src = _make_src(tmp_path / "src")
    state_io.import_dir(str(src))
    real, fired = pg_store.book_load, []

    def hooked(conn, store, account):
        if not fired:
            fired.append(1)
            other = pg_store.connect()
            try:
                pg_store.book_save(other, "fx_books.db", "late", json.dumps(_book(9.0)))
                pg_store.doc_put(other, "champions_late.json", "{}", owner="worker")
            finally:
                other.close()
        return real(conn, store, account)

    monkeypatch.setattr(pg_store, "book_load", hooked)
    first = tmp_path / "first"; state_io.export_dir(str(first))
    assert fired and not (first / "fx_state_late.json").exists()
    assert not (first / "champions_late.json").exists()
    second = tmp_path / "second"; state_io.export_dir(str(second))
    assert (second / "fx_state_late.json").exists()
    assert (second / "champions_late.json").exists()


def test_export_rewrites_db_when_only_the_json_type_changed(pg_backend, tmp_path):
    """T11-I1: 100.0 vs 100 and true vs 1 are equal as Python values, different as JSON."""
    from trading_algo import pg_store
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "full", '{"cash": 100.0, "flag": true}')
    dst = tmp_path / "dst"; state_io.export_dir(str(dst))
    pg_store.book_save(conn, "paper_books.db", "full", '{"cash": 100, "flag": 1}')
    state_io.export_dir(str(dst))
    raw = json.dumps(storage.sqlite_load(str(dst / "paper_books.db"), "full"))
    assert raw == '{"cash": 100, "flag": 1}'
    assert (dst / "paper_state_full.json").read_text() == json.dumps({"cash": 100, "flag": 1}, indent=2)


def test_compare_sees_numeric_and_boolean_type_differences(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d, book, doc in ((a, {"cash": 100.0, "f": True, "z": 0.0}, '{"k": 1.0}'),
                         (b, {"cash": 100, "f": 1, "z": -0.0}, '{"k": 1}')):
        d.mkdir()
        storage.atomic_write_json(str(d / "paper_state_full.json"), book)
        (d / "champions_x.json").write_text(doc)
    out = state_io.compare(str(a), str(b))
    assert any("paper_books.db/full" in line for line in out)
    assert any("champions_x.json" in line for line in out)
    # key order alone is still not a difference
    c = tmp_path / "c"; c.mkdir()
    storage.atomic_write_json(str(c / "paper_state_full.json"), {"z": 0.0, "f": True, "cash": 100.0})
    (c / "champions_x.json").write_text('{"k": 1.0}')
    assert state_io.compare(str(a), str(c)) == []
