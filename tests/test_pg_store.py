"""pg_store against a real Postgres (skipped unless TEST_DATABASE_URL is set)."""
import json
import threading
import time

import pytest

psycopg = pytest.importorskip("psycopg")

from trading_algo import pg_store  # noqa: E402


def test_book_text_round_trips_byte_for_byte(pg_backend):
    conn = pg_store.shared()
    payload = json.dumps({"z": 1, "a": {"y": 2, "b": 3}}, indent=2)
    pg_store.book_save(conn, "paper_books.db", "full", payload)
    got = pg_store.book_load(conn, "paper_books.db", "full")
    assert list(got) == ["z", "a"] and list(got["a"]) == ["y", "b"]
    # The stored text itself is untouched (json, not jsonb).
    raw = conn.execute("SELECT state::text FROM books").fetchone()[0]
    assert raw == payload


def test_book_save_overwrites(pg_backend):
    conn = pg_store.shared()
    pg_store.book_save(conn, "s", "a", '{"v": 1}')
    pg_store.book_save(conn, "s", "a", '{"v": 2}')
    assert pg_store.book_load(conn, "s", "a") == {"v": 2}
    assert pg_store.book_load(conn, "s", "missing") is None


def test_stores_are_separate_namespaces(pg_backend):
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "full", "{}")
    assert pg_store.book_accounts(conn, "fx_books.db") == []
    assert pg_store.book_has(conn, "paper_books.db", "full")
    assert not pg_store.book_has(conn, "fx_books.db", "full")


def test_book_accounts_sorted(pg_backend):
    conn = pg_store.shared()
    for acct in ("zeta", "alpha", "mid"):
        pg_store.book_save(conn, "s", acct, "{}")
    assert pg_store.book_accounts(conn, "s") == ["alpha", "mid", "zeta"]


def test_doc_round_trip_and_keys(pg_backend):
    conn = pg_store.shared()
    pg_store.doc_put(conn, "a/one.json", '{"k": 1}', owner="worker")
    pg_store.doc_put(conn, "a/two.json", '{"k": 2}', owner="git")
    pg_store.doc_put(conn, "b/x_y.json", "{}", owner="git")
    assert pg_store.doc_get(conn, "a/one.json") == {"k": 1}
    assert pg_store.doc_get(conn, "nope") is None
    assert pg_store.doc_keys(conn) == ["a/one.json", "a/two.json", "b/x_y.json"]
    assert pg_store.doc_keys(conn, "a/") == ["a/one.json", "a/two.json"]
    assert pg_store.doc_keys(conn, "b/x_") == ["b/x_y.json"]  # '_' is literal, not a wildcard
    pg_store.doc_put(conn, "a/one.json", '{"k": 9}', owner="git")  # upsert
    assert pg_store.doc_get(conn, "a/one.json") == {"k": 9}


def test_doc_owner_is_checked(pg_backend):
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_store.doc_put(pg_store.shared(), "x.json", "{}", owner="laptop")


def test_job_slot_can_only_be_claimed_once(pg_backend):
    conn = pg_store.shared()
    conn.execute("INSERT INTO job_runs (job, slot) VALUES ('fx', '2026-11-16T23:00Z')")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO job_runs (job, slot) VALUES ('fx', '2026-11-16T23:00Z')")


def test_migrate_is_idempotent(pg_backend):
    pg_store.migrate(pg_store.shared())  # second call must not raise


def test_shared_is_recreated_after_close(pg_backend):
    first = pg_store.shared()
    assert pg_store.shared() is first
    first.close()
    second = pg_store.shared()
    assert second is not first and not second.closed


def test_advisory_lock_blocks_a_second_holder(pg_backend):
    held = threading.Event()
    times: dict[str, float] = {}

    def holder():
        with pg_store.advisory_lock("book:full"):
            held.set()
            time.sleep(0.5)
            times["released"] = time.monotonic()

    def waiter():
        held.wait(timeout=10)
        with pg_store.advisory_lock("book:full"):
            times["acquired"] = time.monotonic()

    a, b = threading.Thread(target=holder), threading.Thread(target=waiter)
    a.start()
    b.start()
    a.join(timeout=15)
    b.join(timeout=15)
    assert not a.is_alive() and not b.is_alive()
    assert times["acquired"] >= times["released"]


def test_advisory_lock_released_on_exception(pg_backend):
    with pytest.raises(RuntimeError):
        with pg_store.advisory_lock("book:x"):
            raise RuntimeError("boom")
    with pg_store.advisory_lock("book:x"):  # would hang if the lock leaked
        pass


def test_only_one_leader(pg_backend):
    a, b = pg_store.connect(), pg_store.connect()
    try:
        assert pg_store.try_leader(a) is True
        assert pg_store.try_leader(b) is False
        a.close()
        # The server releases a closed session's locks asynchronously, so the
        # handover is prompt but not instant: poll with a deadline.
        deadline = time.monotonic() + 5
        while not pg_store.try_leader(b):
            assert time.monotonic() < deadline, "leader lock never handed over"
            time.sleep(0.01)
    finally:
        a.close()
        b.close()


def test_book_stamp_moves_on_save_and_none_when_absent(pg_backend):
    conn = pg_store.shared()
    assert pg_store.book_stamp(conn, "s", "a") is None
    pg_store.book_save(conn, "s", "a", '{"v": 1}')
    t1 = pg_store.book_stamp(conn, "s", "a")
    pg_store.book_save(conn, "s", "a", '{"v": 2}')
    t2 = pg_store.book_stamp(conn, "s", "a")
    assert t1 is not None and t2 > t1


def test_doc_text_is_verbatim_and_none_when_absent(pg_backend):
    conn = pg_store.shared()
    text = '{ "z":1,\n  "a" : [1,2] }\n'          # odd spacing and a trailing newline
    pg_store.doc_put(conn, "d.json", text, owner="worker")
    assert pg_store.doc_text(conn, "d.json") == text
    assert pg_store.doc_text(conn, "nope.json") is None


def test_doc_keys_owner_filter(pg_backend):
    conn = pg_store.shared()
    pg_store.doc_put(conn, "w1.json", "{}", owner="worker")
    pg_store.doc_put(conn, "g1.json", "{}", owner="git")
    pg_store.doc_put(conn, "w2.json", "{}", owner="worker")
    assert pg_store.doc_keys(conn, owner="worker") == ["w1.json", "w2.json"]
    assert pg_store.doc_keys(conn, owner="git") == ["g1.json"]
    assert pg_store.doc_keys(conn, "w2", owner="worker") == ["w2.json"]
    assert pg_store.doc_keys(conn, "g", owner="worker") == []
    assert pg_store.doc_keys(conn) == ["g1.json", "w1.json", "w2.json"]


def test_claim_run_is_unique_and_finish_run_records(pg_backend):
    from datetime import UTC, datetime
    conn = pg_store.shared()
    slot = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)
    rid = pg_store.claim_run(conn, "fx", slot, False)
    assert isinstance(rid, int)
    assert pg_store.claim_run(conn, "fx", slot, True) is None
    assert conn.execute("SELECT status FROM job_runs").fetchone()[0] == "running"
    pg_store.finish_run(conn, rid, "ok", "pass", "log text")
    row = conn.execute("SELECT status, verdict, log, finished_at FROM job_runs WHERE id=%s", (rid,)).fetchone()
    assert row[:3] == ("ok", "pass", "log text") and row[3] is not None


def test_is_unreachable():
    assert pg_store.is_unreachable(psycopg.OperationalError("x"))
    assert not pg_store.is_unreachable(ValueError("x"))


def test_claim_run_recognises_its_own_token_but_not_a_stranger(pg_backend):
    from datetime import UTC, datetime
    conn = pg_store.shared()
    slot = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)
    rid = pg_store.claim_run(conn, "fx", slot, False, "tok")
    assert pg_store.claim_run(conn, "fx", slot, False, "tok") == rid       # our own retry
    assert pg_store.claim_run(conn, "fx", slot, False, "other") is None    # genuine duplicate
    pg_store.finish_run(conn, rid, "ok", None, "done")
    assert pg_store.claim_run(conn, "fx", slot, False, "tok") is None      # finished: not a retry


def test_every_connection_has_tcp_keepalives_and_a_user_timeout(pg_backend):
    conn = pg_store.connect()
    try:
        got = conn.info.get_parameters()
        assert {k: got.get(k) for k in ("keepalives", "keepalives_idle", "keepalives_interval",
                                        "keepalives_count", "tcp_user_timeout", "connect_timeout")} == {
            "keepalives": "1", "keepalives_idle": "30", "keepalives_interval": "10",
            "keepalives_count": "3", "tcp_user_timeout": "60000", "connect_timeout": "10"}
    finally:
        conn.close()


def test_the_leader_connection_keeps_its_server_side_options(pg_backend, monkeypatch):
    from trading_algo.worker import __main__ as worker
    conn = pg_store.connect(worker._leader_url())
    try:
        assert conn.execute("SHOW tcp_keepalives_idle").fetchone()[0] == "30"
        assert conn.info.get_parameters()["tcp_user_timeout"] == "60000"
    finally:
        conn.close()
