"""The worker's jobs must be the workflows' scheduled commands, step for step."""
from __future__ import annotations

import json
import re
from pathlib import Path

from trading_algo.worker import jobs, schedule

FIXTURES = Path(__file__).parent / "fixtures" / "workflows_2026-11-14"
P = ("python", "-m")
PRUNE = ("find", "trading_algo/forex/.cache", "-mtime", "+7", "-delete")


def _argvs(name):
    return [s.argv for s in jobs.build_jobs("python")[name].steps]


def test_keys_match_the_schedule():
    assert set(jobs.build_jobs("python")) == set(schedule.SCHEDULE)


def test_audit_flags():
    built = jobs.build_jobs("python")
    assert {k for k, j in built.items() if j.audit} == {"equity", "fx", "daytrader"}
    assert all(j.name == k for k, j in built.items())


def test_equity():
    steps = jobs.build_jobs("python")["equity"].steps
    got = [(s.argv, s.when, s.best_effort, s.fallback) for s in steps]
    assert got == [
        (P + ("trading_algo.paper_trade", "--account", "full", "--init", "--capital", "100000"), "equity_missing:full", False, None),
        (P + ("trading_algo.engine", "--once", "--account", "full"), None, False, None),
        (P + ("trading_algo.paper_trade", "--account", "small", "--init", "--capital", "1000", "--regions", "US"), "equity_missing:small", False, None),
        (P + ("trading_algo.engine", "--once", "--account", "small"), None, False, None),
        (P + ("trading_algo.paper_trade", "--account", "ultra", "--init", "--capital", "10000", "--profile", "ultra"), "equity_missing:ultra", False, None),
        (P + ("trading_algo.engine", "--once", "--account", "ultra"), None, False, None),
        (P + ("trading_algo.paper_trade", "--account", "experimental", "--init", "--capital", "10000", "--profile", "experimental"), "equity_missing:experimental", False, None),
        (P + ("trading_algo.engine", "--once", "--account", "experimental"), None, False, None),
    ]


def test_fx():
    steps = jobs.build_jobs("python")["fx"].steps
    assert [s.argv for s in steps] == [
        PRUNE,
        P + ("trading_algo.forex.paper", "--init"),
        ("rm", "-rf", "trading_algo/forex/models"),
        P + ("trading_algo.forex.train", "--seeds", "2", "--no-ml", "--models-dir", "trading_algo/forex/models"),
        P + ("trading_algo.forex.engine", "--once", "--champions", "--ml"),
        *[P + ("trading_algo.forex.run_backtest", "--account", a) for a in ("matt", "partner", "multiasset", "daytrader")],
    ]
    assert [s.best_effort for s in steps] == [True, False, False, True, False, True, True, True, True]
    assert all(s.when is None and s.fallback is None for s in steps)


def _full(name):
    return [(s.argv, s.when, s.best_effort, s.fallback)
            for s in jobs.build_jobs("python")[name].steps]


def test_daytrader():
    assert _full("daytrader") == [
        (PRUNE, None, True, None),
        (P + ("trading_algo.forex.paper", "--init"), None, False, None),
        (P + ("trading_algo.forex.engine", "--once", "--account", "daytrader"), None, False, None),
    ]


def test_swarm():
    assert _full("swarm") == [
        (PRUNE, None, True, None),
        (P + ("trading_algo.forex.paper", "--init"), None, False, None),
        (P + ("trading_algo.forex.evolve", "--all", "--generations", "12", "--pop", "40"), None, False, None),
        (P + ("trading_algo.forex.champions", "--all"), None, False, None),
    ]


def test_monthly_report():
    steps = jobs.build_jobs("python")["monthly_report"].steps
    assert steps[0].argv == ("mkdir", "-p", "/tmp/reports")
    assert steps[0].when is None
    expected = [steps[0].argv]
    for a in ("full", "small", "ultra", "experimental"):
        expected += [
            P + ("trading_algo.tearsheet", "--account", a, "--out", f"/tmp/reports/tearsheet_{a}.md"),
            P + ("trading_algo.tax", "--account", a),
            *[P + ("trading_algo.paper_trade", "--account", a, f"--{r}") for r in ("tca", "attribution", "reconcile", "promotion")],
        ]
    assert [s.argv for s in steps] == expected
    for s in steps[1:]:
        assert s.best_effort
        assert s.when == f"equity_exists:{s.argv[s.argv.index('--account') + 1]}"
    taxes = [s for s in steps if "trading_algo.tax" in s.argv]
    assert len(taxes) == 4
    for s in taxes:
        assert s.fallback == s.argv + ("--no-dividends",)
    assert all(s.fallback is None for s in steps if s not in taxes)


def test_gitsync():
    j = jobs.build_jobs("python")["gitsync"]
    assert [s.argv for s in j.steps] == [P + ("trading_algo.worker.gitsync", "sync")]
    assert not j.audit


def test_default_python_is_sys_executable():
    import sys
    assert jobs.build_jobs()["gitsync"].steps[0].argv[0] == sys.executable


def test_models_are_cleared_before_training():
    argvs = _argvs("fx")
    assert argvs.index(("rm", "-rf", "trading_algo/forex/models")) < next(
        i for i, a in enumerate(argvs) if "trading_algo.forex.train" in a)


def test_equity_accounts_match_the_workflow():
    acc = json.loads(re.search(r"ACCOUNTS: '(.+)'", (FIXTURES / "paper-trade.yml").read_text()).group(1))
    assert tuple((a["name"], a["capital"], a["regions"], a["profile"]) for a in acc) == jobs.EQUITY_ACCOUNTS


def _loop(fixture, pattern):
    return tuple(re.search(pattern, (FIXTURES / fixture).read_text()).group(1).split())


def test_constants_match_the_workflows():
    assert jobs.FX_BACKTEST_ACCOUNTS == _loop("fx-paper.yml", r"for acct in ([a-z ]+);")
    assert jobs.REPORT_ACCOUNTS == _loop("monthly-report.yml", r"for acct in ([a-z ]+);")
    assert jobs.REPORTS == _loop("monthly-report.yml", r"for report in ([a-z ]+);")
    sw = (FIXTURES / "fx-swarm.yml").read_text()
    assert f"|| '{jobs.SWARM_GENERATIONS}'" in sw and f"|| '{jobs.SWARM_POP}'" in sw


def test_regions_are_word_split_like_the_unquoted_shell_expansion(monkeypatch):
    monkeypatch.setattr(jobs, "EQUITY_ACCOUNTS", (("x", 5, "US UK", ""),))
    init = jobs.build_jobs("python")["equity"].steps[0].argv
    assert init[-3:] == ("--regions", "US", "UK")


def test_every_when_names_a_known_predicate_and_account():
    allowed = {"equity_missing": {a[0] for a in jobs.EQUITY_ACCOUNTS},
               "equity_exists": set(jobs.REPORT_ACCOUNTS)}
    seen = set()
    for job in jobs.build_jobs("python").values():
        for s in job.steps:
            if s.when:
                pred, arg = s.when.split(":", 1)
                assert pred in jobs.PREDICATES
                assert arg in allowed[pred]
                seen.add(pred)
    assert seen == set(jobs.PREDICATES)


def test_predicates_use_account_exists(monkeypatch):
    from trading_algo import paper_trade
    monkeypatch.setattr(paper_trade, "account_exists", lambda a: a == "full")
    assert jobs.PREDICATES["equity_exists"]("full") is True
    assert jobs.PREDICATES["equity_missing"]("full") is False
    assert jobs.PREDICATES["equity_missing"]("small") is True


def test_fx_jobs_start_with_a_best_effort_cache_prune():
    for name in ("fx", "daytrader", "swarm"):
        first = jobs.build_jobs("python")[name].steps[0]
        assert first.argv == PRUNE and first.best_effort is True, name
