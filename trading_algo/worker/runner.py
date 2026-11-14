"""Run one job: claim the slot, run the steps, audit, record, alert.

Behaves like GitHub's runner did: bash ``-e`` (stop on the first failure that is
not tolerated), the audit still runs after a failure, a slot is never run twice
(the ``job_runs`` row is claimed BEFORE any step), output is never lost (it goes
to stdout for Railway and into ``job_runs.log``), no secret value reaches either,
and a hung step is killed so one job cannot wedge the worker.
"""
from __future__ import annotations

import collections
import os
import re
import signal
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import trading_algo
from trading_algo import notifications
from trading_algo.worker.jobs import PREDICATES, Job, Step

LOG_CAP = 200_000
STEP_TIMEOUT_SECONDS = int(os.environ.get("WORKER_STEP_TIMEOUT", "1800"))

_SECRET_NAME = re.compile(r"SECRET|TOKEN|PASSWORD|DATABASE_URL|API_KEY|WEBHOOK", re.I)
_MIN_SECRET = 8


@dataclass
class RunResult:
    status: str
    verdict: str | None
    log: str


@dataclass
class StepsResult:
    ok: bool
    reason: str | None = None


def _secret_values(child_env: dict | None) -> list[str]:
    merged = {**os.environ, **(child_env or {})}
    vals = {v for k, v in merged.items() if _SECRET_NAME.search(k) and len(v) >= _MIN_SECRET}
    return sorted(vals, key=len, reverse=True)  # longest first: no partial leaks


def _redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        text = text.replace(s, "[redacted]")
    return text


def redact_secrets(text: str) -> str:
    """Replace the value of every secret-named env var (>= 8 chars) with [redacted]."""
    return _redact(text, _secret_values(None))


class _Log:
    """Output sink: redact, echo to stdout with a ``[job] `` prefix, keep the tail."""

    def __init__(self, job: str, secrets: list[str]) -> None:
        self.job, self.secrets = job, secrets
        self._lines: collections.deque[str] = collections.deque()
        self._size = 0

    def append(self, line: str) -> None:
        line = _redact(line.replace("\x00", ""), self.secrets)
        if not line.endswith("\n"):
            line += "\n"
        print(f"[{self.job}] {line}", end="", flush=True)
        self._lines.append(line)
        self._size += len(line)
        while len(self._lines) > 1 and self._size - len(self._lines[0]) >= LOG_CAP:
            self._size -= len(self._lines.popleft())

    def text(self) -> str:
        return "".join(self._lines)[-LOG_CAP:]


def _child_env(env: dict | None) -> dict:
    child = dict(os.environ if env is None else env)
    child["PYTHONUNBUFFERED"] = "1"
    return child


def _default_cwd() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(trading_algo.__file__)))


def _exec(argv: tuple[str, ...], cwd: str | None, env: dict | None, out: Any) -> tuple[int, bool]:
    """Run one command, streaming merged output into ``out``; returns (code, timed_out)."""
    out.append("$ " + " ".join(argv))
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd or _default_cwd(), env=_child_env(env), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1, start_new_session=True)
    except OSError as exc:  # bash reports an unrunnable command as exit 127
        out.append(f"could not start: {exc}")
        return 127, False
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    timer = threading.Timer(STEP_TIMEOUT_SECONDS, kill)
    timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            out.append(line)
        code = proc.wait()
    finally:
        timer.cancel()
        try:  # reap stragglers that outlived the step
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if timed_out.is_set():
        out.append(f"timed out after {STEP_TIMEOUT_SECONDS} s")
    return code, timed_out.is_set()


def _failure(argv: tuple[str, ...], code: int, timed_out: bool) -> str:
    cmd = " ".join(argv)
    return f"step '{cmd}' timed out after {STEP_TIMEOUT_SECONDS} s" if timed_out \
        else f"step '{cmd}' exited {code}"


def _run_one(step: Step, cwd, env, out) -> str | None:
    """Run a step (and its fallback); a failure reason, or None on success."""
    code, to = _exec(step.argv, cwd, env, out)
    if code == 0 and not to:
        return None
    reason = _failure(step.argv, code, to)
    if step.fallback is None:
        return reason
    out.append(f"{reason}; running fallback")
    code, to = _exec(step.fallback, cwd, env, out)
    return None if code == 0 and not to else _failure(step.fallback, code, to)


def run_steps(job: Job, *, cwd: str | None, env: dict | None, out: Any) -> StepsResult:
    """bash ``-e`` over the job's steps; needs no database."""
    for step in job.steps:
        if step.when is not None:
            name, _, arg = step.when.partition(":")
            if name not in PREDICATES:
                raise ValueError(f"unknown step predicate {name!r} in job {job.name!r}")
            if not PREDICATES[name](arg):
                out.append(f"skipped: {step.when} is false ({' '.join(step.argv)})")
                continue
        reason = _run_one(step, cwd, env, out)
        if reason is None:
            continue
        out.append(reason)
        if step.best_effort:
            out.append("best-effort step failed; continuing")
            continue
        return StepsResult(False, reason)
    return StepsResult(True)


def audit(python: str, cwd: str | None, env: dict | None, out: Any) -> str:
    """verify report (alerts on), then the strict gate; the gate's exit is the verdict."""
    _exec((python, "-m", "trading_algo.verify"), cwd, env, out)
    code, to = _exec((python, "-m", "trading_algo.verify", "--strict", "--no-alert"), cwd, env, out)
    if to:
        return "unknown"
    return {0: "pass", 1: "error"}.get(code, "unknown")


def _when(slot: datetime) -> str:
    s = slot.astimezone(UTC)
    return f"{s:%H:%M} UTC on {s:%Y-%m-%d}"


def _claim(conn, job: Job, slot: datetime, manual: bool, token: str):
    """(conn, run_id|None). One retry on a fresh shared connection if it went stale."""
    from trading_algo import pg_store
    for attempt in (1, 2):
        try:
            c = pg_store.shared() if conn is None else conn
            return c, pg_store.claim_run(c, job.name, slot, manual, token)
        except Exception as exc:
            if not pg_store.is_unreachable(exc) or attempt == 2:
                raise
            if conn is None:
                pg_store.reset_shared()
    raise AssertionError("unreachable")  # pragma: no cover


def run_job(job: Job, slot: datetime, *, conn=None, python: str = sys.executable,
            cwd: str | None = None, env: dict | None = None, audit_fn=audit,
            manual: bool = False) -> RunResult | None:
    """Run ``job`` for ``slot``; None if that slot was already claimed.

    ``conn`` (default ``pg_store.shared()``) must be autocommit."""
    from trading_algo import pg_store

    secrets = _secret_values(env)
    owns_shared = conn is None
    token = uuid.uuid4().hex  # same token on the retry: a committed-but-unacknowledged claim is ours
    try:
        conn, run_id = _claim(conn, job, slot, manual, token)
    except Exception as exc:
        if not pg_store.is_unreachable(exc):
            raise
        notifications.notify(
            "worker_db_unreachable",
            f"The {job.name} job due {_when(slot)} did not run because the database could not be reached.",
            level="error", job=job.name, slot=slot.isoformat())
        return RunResult("failed", None, _redact(f"database unreachable: {exc}".strip(), secrets))
    if run_id is None:
        return None

    log = _Log(job.name, secrets)
    status = "failed"
    verdict: str | None = None
    reason: str | None = None

    def alert(why: str) -> None:
        notifications.notify(
            "worker_job_failed",
            _redact(f"The {job.name} job due {_when(slot)} failed: {why}.", secrets),
            level="error", job=job.name, slot=slot.isoformat())

    try:
        res = run_steps(job, cwd=cwd, env=env, out=log)
        status, reason = ("ok" if res.ok else "failed"), res.reason
        if job.audit:
            verdict = audit_fn(python, cwd, env, log)
    except Exception as exc:
        log.append(f"worker error: {exc!r}")
        _record(conn, run_id, "failed", verdict, log.text(), job, slot, secrets, owns_shared)
        alert(f"the worker hit an error: {exc!r}")
        raise
    _record(conn, run_id, status, verdict, log.text(), job, slot, secrets, owns_shared)
    if status == "failed" or verdict == "error":
        alert(reason or "the audit gate reported an error")
    return RunResult(status, verdict, log.text())


def _record(conn, run_id, status, verdict, text, job: Job, slot: datetime, secrets,
            owns_shared: bool) -> None:
    """Write the outcome; if that fails, say so loudly (the result is still returned)."""
    from trading_algo import pg_store
    try:
        try:
            pg_store.finish_run(conn, run_id, status, verdict, text)
        except Exception:
            if owns_shared:  # an injected conn is never closed or replaced
                pg_store.reset_shared()
                conn = pg_store.shared()
            pg_store.finish_run(conn, run_id, status, verdict, text)
    except Exception as exc:
        print(_redact(f"[{job.name}] could not record the run: {exc!r}", secrets), flush=True)
        notifications.notify(
            "worker_record_failed",
            f"The {job.name} job due {_when(slot)} finished ({status}) but its result could not be saved.",
            level="error", job=job.name, slot=slot.isoformat())
