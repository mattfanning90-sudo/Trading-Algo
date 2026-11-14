"""Running one job: bash -e step semantics, claim-first, redaction, alerts."""
from __future__ import annotations

import sys
from datetime import UTC, datetime

import pytest

from trading_algo import notifications
from trading_algo.worker import runner
from trading_algo.worker.jobs import Job, Step

SLOT = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)
PY = sys.executable


def S(code, **kw):
    return Step((PY, "-c", code), **kw)


def ok_audit(python, cwd, env, out):
    out.append("audit ran\n")
    return "pass"


@pytest.fixture
def sent(monkeypatch):
    got = []
    monkeypatch.setattr(notifications, "notify",
                        lambda event, message, level="info", channel=None, **f:
                        got.append({"event": event, "message": message, "level": level, **f}))
    return got


def _row(job="j"):
    from trading_algo import pg_store
    return pg_store.shared().execute(
        "SELECT status, verdict, log, finished_at, manual FROM job_runs WHERE job=%s", (job,)).fetchone()


# ---- pure step semantics (no database) ----

def _steps(steps, **kw):
    log = runner._Log("j", runner._secret_values({}))
    res = runner.run_steps(Job("j", tuple(steps), False), cwd=None, env=None, out=log, **kw)
    return res, log.text()


def test_failure_stops_remaining_steps():
    res, log = _steps([S("print('one')"), S("import sys; sys.exit(3)"), S("print('three')")])
    assert not res.ok and "exited 3" in res.reason
    assert "one" in log and "three" not in log


def test_best_effort_failure_continues():
    res, log = _steps([S("import sys; sys.exit(1)", best_effort=True), S("print('after')")])
    assert res.ok and "after" in log


def test_fallback_runs_when_primary_fails():
    res, log = _steps([S("import sys; sys.exit(1)", fallback=(PY, "-c", "print('fb')")), S("print('next')")])
    assert res.ok and "fb" in log and "next" in log


def test_fallback_also_fails_stops():
    res, log = _steps([S("import sys; sys.exit(1)", fallback=(PY, "-c", "import sys; sys.exit(2)")),
                       S("print('never')")])
    assert not res.ok and "exited 2" in res.reason and "never" not in log


def test_best_effort_pair_failing_continues():
    res, log = _steps([S("import sys; sys.exit(1)", best_effort=True,
                         fallback=(PY, "-c", "import sys; sys.exit(2)")), S("print('go')")])
    assert res.ok and "go" in log


def test_false_predicate_skips(monkeypatch):
    monkeypatch.setitem(runner.PREDICATES, "equity_missing", lambda a: False)
    res, log = _steps([S("print('INITOUT')", when="equity_missing:full"), S("print('RUNOUT')")])
    assert res.ok and "skipped" in log and "INITOUT\n" not in log and "RUNOUT\n" in log


def test_true_predicate_runs(monkeypatch):
    monkeypatch.setitem(runner.PREDICATES, "equity_missing", lambda a: a == "full")
    _, log = _steps([S("print('INITOUT')", when="equity_missing:full")])
    assert "INITOUT\n" in log.replace("$ ", "\n") and "skipped" not in log


def test_unknown_predicate_raises():
    with pytest.raises(ValueError):
        _steps([S("print(1)", when="nope:x")])


def test_timeout_kills_and_fails(monkeypatch):
    monkeypatch.setattr(runner, "STEP_TIMEOUT_SECONDS", 1)
    res, log = _steps([S("import time; time.sleep(30)"), S("print('AFTERSTEP')")])
    assert not res.ok and "timed out after 1 s" in log and "AFTERSTEP" not in log


def test_redaction_of_values(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_supersecretvalue")
    monkeypatch.setenv("SHORT_TOKEN", "abc")
    assert runner.redact_secrets("x ghp_supersecretvalue y abc") == "x [redacted] y abc"


def test_stdout_is_redacted_and_prefixed(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_supersecretvalue")
    _, log = _steps([S("import os; print(os.environ['GITHUB_TOKEN'])")])
    out = capsys.readouterr().out
    assert "ghp_supersecretvalue" not in out and "ghp_supersecretvalue" not in log
    assert "[j] [redacted]" in out and "[redacted]" in log


def test_child_env_unbuffered_and_cwd(tmp_path):
    from pathlib import Path

    import trading_algo
    root = str(Path(trading_algo.__file__).resolve().parent.parent)
    res, log = _steps([S("import os; print('CWD', os.getcwd(), os.environ['PYTHONUNBUFFERED'])")])
    assert f"CWD {root} 1" in log


def test_log_keeps_only_tail():
    log = runner._Log("j", [])
    log.append("a" * (runner.LOG_CAP + 10) + "\n")
    log.append("tail\n")
    t = log.text()
    assert len(t) == runner.LOG_CAP and t.endswith("tail\n")


# ---- with the database ----

def test_success_records_ok_and_pass(pg_backend, sent):
    r = runner.run_job(Job("j", (S("print('hi')"),), True), SLOT, audit_fn=ok_audit)
    assert (r.status, r.verdict) == ("ok", "pass")
    status, verdict, log, fin, manual = _row()
    assert (status, verdict, manual) == ("ok", "pass", False) and fin is not None
    assert "hi" in log and "audit ran" in log and sent == []


def test_no_audit_records_null_verdict(pg_backend, sent):
    r = runner.run_job(Job("j", (S("pass"),), False), SLOT)
    assert r.verdict is None and _row()[1] is None


def test_failing_step_stops_but_audit_runs(pg_backend, sent):
    calls = []

    def audit(python, cwd, env, out):
        calls.append(1)
        return "pass"

    r = runner.run_job(Job("j", (S("print(1)"), S("import sys; sys.exit(1)"), S("print('third')")), True),
                       SLOT, audit_fn=audit)
    assert r.status == "failed" and calls == [1] and "third" not in r.log
    assert len(sent) == 1


def test_same_slot_twice_returns_none(pg_backend, sent):
    job = Job("j", (S("print('x')"),), False)
    assert runner.run_job(job, SLOT) is not None
    job2 = Job("j", (S("open(%r,'w')" % str(pg_backend / "ran")),), False)
    assert runner.run_job(job2, SLOT) is None
    assert not (pg_backend / "ran").exists()


def test_manual_flag_recorded(pg_backend):
    runner.run_job(Job("j", (S("pass"),), False), SLOT, manual=True)
    assert _row()[4] is True


def test_stored_log_is_tail(pg_backend):
    n = runner.LOG_CAP + 10
    runner.run_job(Job("j", (S(f"print('x'*{n})"),), False), SLOT)
    assert len(_row()[2]) == runner.LOG_CAP


def test_failure_sends_one_alert(pg_backend, sent):
    runner.run_job(Job("fx", (S("import sys; sys.exit(1)"),), True), SLOT,
                   audit_fn=lambda *a: "error")
    assert len(sent) == 1
    a = sent[0]
    assert a["event"] == "worker_job_failed" and a["level"] == "error" and a["job"] == "fx"
    assert "fx job" in a["message"] and "23:00 UTC on 2026-11-16" in a["message"] and "exited 1" in a["message"]


def test_audit_error_alerts_once(pg_backend, sent):
    r = runner.run_job(Job("j", (S("pass"),), True), SLOT, audit_fn=lambda *a: "error")
    assert r.status == "ok" and r.verdict == "error" and len(sent) == 1


def test_secret_not_in_stored_log(pg_backend, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_supersecretvalue")
    runner.run_job(Job("j", (S("import os; print(os.environ['GITHUB_TOKEN'])"),), False), SLOT)
    log = _row()[2]
    assert "ghp_supersecretvalue" not in log and "[redacted]" in log


def test_exception_in_steps_marks_failed_and_reraises(pg_backend, sent):
    with pytest.raises(ValueError):
        runner.run_job(Job("j", (S("pass", when="nope:x"),), False), SLOT)
    assert _row()[0] == "failed"


def test_audit_runs_report_then_strict_gate_and_maps_exits(monkeypatch):
    seen, codes = [], iter([0, 0, 0, 1, 0, 2, 5, 0])
    monkeypatch.setattr(runner, "_exec", lambda argv, cwd, env, out: (seen.append(argv), (next(codes), False))[1])
    assert runner.audit("py", None, None, []) == "pass"
    assert seen == [("py", "-m", "trading_algo.verify"),
                    ("py", "-m", "trading_algo.verify", "--strict", "--no-alert")]
    assert runner.audit("py", None, None, []) == "error"
    assert runner.audit("py", None, None, []) == "unknown"   # gate exit 2
    assert runner.audit("py", None, None, []) == "pass"      # report's own exit is ignored


def test_runner_does_not_import_psycopg():
    import inspect
    assert "psycopg" not in runner.__dict__
    assert "psycopg" not in inspect.getsource(runner)


def test_nul_bytes_are_stripped():
    log = runner._Log("j", [])
    log.append("a\x00b\n")
    assert log.text() == "ab\n"


def test_spawn_failure_is_exit_127_and_honours_best_effort():
    missing = ("/no/such/binary",)
    res, log = _steps([Step(missing, best_effort=True), S("print('NEXT')")])
    assert res.ok and "could not start" in log and "NEXT\n" in log
    res, log = _steps([Step(missing, fallback=(PY, "-c", "print('FB')"))])
    assert res.ok and "FB\n" in log
    res, _ = _steps([Step(missing)])
    assert not res.ok and "exited 127" in res.reason


def test_timeout_kills_the_whole_process_group(monkeypatch, tmp_path):
    import os
    import time
    monkeypatch.setattr(runner, "STEP_TIMEOUT_SECONDS", 2)
    code = ("import subprocess,sys,time;"
            "p=subprocess.Popen(['sleep','60']);print('GC',p.pid,flush=True);time.sleep(60)")
    t0 = time.monotonic()
    _, log = _steps([S(code)])
    assert time.monotonic() - t0 < 10  # a leader-only kill leaves the grandchild holding the pipe
    pid = int(log.split("GC ")[1].split()[0])
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild survived the timeout")


def test_secret_in_argv_not_in_alert(pg_backend, sent, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_supersecretvalue")
    step = Step((PY, "-c", "import sys; sys.exit(1)", "ghp_supersecretvalue"))
    runner.run_job(Job("j", (step,), False), SLOT)
    assert len(sent) == 1 and "ghp_supersecretvalue" not in sent[0]["message"]
    assert "[redacted]" in sent[0]["message"]


def test_predicate_error_sends_one_alert_and_reraises(pg_backend, sent, monkeypatch):
    def boom(a):
        raise RuntimeError("db down")
    monkeypatch.setitem(runner.PREDICATES, "equity_missing", boom)
    with pytest.raises(RuntimeError):
        runner.run_job(Job("j", (S("pass", when="equity_missing:full"),), False), SLOT)
    assert _row()[0] == "failed"
    assert [a["event"] for a in sent] == ["worker_job_failed"]


def test_stale_shared_connection_still_runs_the_job(pg_backend, sent):
    from trading_algo import pg_store
    conn = pg_store.shared()
    pid = conn.info.backend_pid
    with pg_store.connect() as admin:
        admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
    r = runner.run_job(Job("j", (S("print('RAN')"),), False), SLOT)
    assert r.status == "ok" and "RAN" in r.log and sent == []
    assert _row()[0] == "ok"


def test_record_failure_retries_once_then_alerts(pg_backend, sent, monkeypatch, capsys):
    from trading_algo import pg_store
    calls = []

    def bad(conn, *a):
        calls.append(1)
        raise RuntimeError("write failed")
    monkeypatch.setattr(pg_store, "finish_run", bad)
    r = runner.run_job(Job("j", (S("print('x')"),), False), SLOT)
    assert r.status == "ok" and len(calls) == 2
    assert [a["event"] for a in sent] == ["worker_record_failed"]


def test_db_unreachable_skips_and_alerts(monkeypatch, sent):
    pytest.importorskip("psycopg")
    from trading_algo import pg_store
    pg_store.reset_shared()
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    ran = []
    job = Job("j", (S("print(1)"),), False)
    monkeypatch.setattr(runner, "run_steps", lambda *a, **k: ran.append(1))
    r = runner.run_job(job, SLOT)
    assert r.status == "failed" and r.verdict is None and not ran
    assert sent[-1]["event"] == "worker_db_unreachable" and sent[-1]["level"] == "error"
    assert "j" in sent[-1]["message"] and "2026-11-16" in sent[-1]["message"]


def test_lost_claim_reply_still_runs_the_job(pg_backend, sent, monkeypatch):
    from trading_algo import pg_store
    real, calls = pg_store.claim_run, []

    def lossy(*a, **k):
        calls.append(1)
        rid = real(*a, **k)
        if len(calls) == 1:
            raise psycopg.OperationalError("reply lost")
        return rid
    psycopg = pytest.importorskip("psycopg")
    monkeypatch.setattr(pg_store, "claim_run", lossy)
    r = runner.run_job(Job("j", (S("print('RAN')"),), False), SLOT)
    assert len(calls) == 2 and r is not None and r.status == "ok" and "RAN" in r.log
    assert _row()[0] == "ok" and sent == []


def test_injected_conn_is_not_reset_on_record_retry(pg_backend, sent, monkeypatch):
    from trading_algo import pg_store
    mine = pg_store.connect()
    resets, real, n = [], pg_store.finish_run, []
    monkeypatch.setattr(pg_store, "reset_shared", lambda: resets.append(1))

    def flaky(conn, *a):
        n.append(1)
        if len(n) == 1:
            raise RuntimeError("once")
        return real(conn, *a)
    monkeypatch.setattr(pg_store, "finish_run", flaky)
    r = runner.run_job(Job("j", (S("pass"),), False), SLOT, conn=mine)
    assert r.status == "ok" and not mine.closed and resets == [] and sent == []
    assert _row()[0] == "ok"
    mine.close()
