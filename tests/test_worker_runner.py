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
    _, log = _steps([S("print('init')", when="equity_missing:full")])
    assert "init" in log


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
    res, log = _steps([S("import os; print(os.environ['PYTHONUNBUFFERED'], os.getcwd())")])
    assert "1 " in log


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
    ran = []
    job2 = Job("j", (S("open(%r,'w')" % str(pg_backend / "ran")),), False)
    assert runner.run_job(job2, SLOT) is None
    assert not (pg_backend / "ran").exists() and ran == []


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


def test_audit_default_maps_exit_codes(monkeypatch):
    codes = iter([0, 0, 0, 1])
    monkeypatch.setattr(runner, "_exec", lambda *a, **k: (next(codes), False))
    assert runner.audit(PY, None, None, []) == "pass"
    assert runner.audit(PY, None, None, []) == "error"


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
