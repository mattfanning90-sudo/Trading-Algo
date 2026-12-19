"""The worker's jobs: the commands the GitHub workflows ran, as plain data.

Each job is the exact subprocess sequence of the scheduled (non-dispatch) run of
the workflow it replaces (pinned in tests/fixtures/workflows_2026-11-14), minus
what the worker does not own: dashboard export and site build, Pages deploy, git
commits, step-summary plumbing, the ``mkdir -p state public`` steps (``public``
is site-only; Postgres mode needs no state dir), and the audit (``verify`` report + strict gate),
which the runner adds for jobs with ``audit=True``. Scheduled-run values of the
workflow variables are baked in: SYNTH empty, USE_ML true, 12 generations, pop 40.

Working directory contract: the models clear (``rm -rf trading_algo/forex/models``)
and ``--models-dir trading_algo/forex/models`` are relative to the cwd, which must
be the repo root that ``trading_algo`` is imported from (the engine reads
``dirname(fx_book.__file__)/models``). The runner defaults cwd to that root.

One deliberate addition vs the workflows: the fx, daytrader and swarm jobs begin
with a best-effort ``find trading_algo/forex/.cache -mtime +7 -delete``. On GitHub
``scripts/build_site.sh`` pruned FX price data older than 7 days; the worker never
runs build_site, so without this the cache would grow and go stale unbounded.

The runner (not this module) applies bash ``-e`` semantics: a failing step stops
the job unless ``best_effort``; ``fallback`` runs when the step fails.
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    argv: tuple[str, ...]
    best_effort: bool = False
    fallback: tuple[str, ...] | None = None
    when: str | None = None  # "<predicate>:<arg>", see PREDICATES


@dataclass(frozen=True)
class Job:
    name: str
    steps: tuple[Step, ...]
    audit: bool


def _equity_missing(account: str) -> bool:
    from trading_algo import paper_trade  # lazy: keeps this module cheap to import
    return not paper_trade.account_exists(account)


def _equity_exists(account: str) -> bool:
    from trading_algo import paper_trade
    return paper_trade.account_exists(account)


PREDICATES: dict[str, Callable[[str], bool]] = {
    "equity_missing": _equity_missing,
    "equity_exists": _equity_exists,
}

# (name, capital, regions, profile): verbatim from paper-trade.yml ACCOUNTS.
EQUITY_ACCOUNTS = (
    ("full", 100000, "", ""),
    ("small", 1000, "US", ""),
    ("ultra", 10000, "", "ultra"),
    ("experimental", 10000, "", "experimental"),
)
FX_BACKTEST_ACCOUNTS = ("matt", "partner", "multiasset", "daytrader")
SWARM_GENERATIONS, SWARM_POP = 12, 40
REPORT_ACCOUNTS = ("full", "small", "ultra", "experimental")
REPORTS = ("tca", "attribution", "reconcile", "promotion")

# Restores GitHub's <= 7-day FX price-data age (see module docstring).
PRUNE_FX_CACHE = Step(("find", "trading_algo/forex/.cache", "-mtime", "+7", "-delete"),
                      best_effort=True)

MODELS_DIR = "trading_algo/forex/models"
REPORT_DIR = "/tmp/reports"  # nosec B108 - the worker container has one user


def build_jobs(python: str = sys.executable) -> dict[str, Job]:
    def m(module: str, *args: str) -> tuple[str, ...]:
        return (python, "-m", f"trading_algo.{module}", *args)

    equity: list[Step] = []
    for name, capital, regions, profile in EQUITY_ACCOUNTS:
        init = m("paper_trade", "--account", name, "--init", "--capital", str(capital))
        if regions:
            init += ("--regions", *regions.split())  # workflow expands it unquoted
        if profile:
            init += ("--profile", profile)
        equity.append(Step(init, when=f"equity_missing:{name}"))
        equity.append(Step(m("engine", "--once", "--account", name)))

    fx = [
        PRUNE_FX_CACHE,
        Step(m("forex.paper", "--init")),
        Step(("rm", "-rf", MODELS_DIR)),  # design 5.3: no carried-over models
        Step(m("forex.train", "--seeds", "2", "--no-ml", "--models-dir", MODELS_DIR),
             best_effort=True),
        Step(m("forex.engine", "--once", "--champions", "--ml")),
        *[Step(m("forex.run_backtest", "--account", a), best_effort=True)
          for a in FX_BACKTEST_ACCOUNTS],
    ]

    report: list[Step] = [Step(("mkdir", "-p", REPORT_DIR))]
    for a in REPORT_ACCOUNTS:
        when = f"equity_exists:{a}"
        tax = m("tax", "--account", a)
        report.append(Step(m("tearsheet", "--account", a, "--out",
                             f"{REPORT_DIR}/tearsheet_{a}.md"),
                           best_effort=True, when=when))
        report.append(Step(tax, best_effort=True,
                           fallback=tax + ("--no-dividends",), when=when))
        report += [Step(m("paper_trade", "--account", a, f"--{r}"),
                        best_effort=True, when=when)
                   for r in REPORTS]

    return {
        "equity": Job("equity", tuple(equity), audit=True),
        "fx": Job("fx", tuple(fx), audit=True),
        "daytrader": Job("daytrader", (
            PRUNE_FX_CACHE,
            Step(m("forex.paper", "--init")),
            Step(m("forex.engine", "--once", "--account", "daytrader")),
        ), audit=True),
        "swarm": Job("swarm", (
            PRUNE_FX_CACHE,
            Step(m("forex.paper", "--init")),
            Step(m("forex.evolve", "--all", "--generations", str(SWARM_GENERATIONS),
                   "--pop", str(SWARM_POP))),
            Step(m("forex.champions", "--all")),
        ), audit=False),
        "monthly_report": Job("monthly_report", tuple(report), audit=False),
        "gitsync": Job("gitsync", (Step(m("worker.gitsync", "sync")),), audit=False),
    }
