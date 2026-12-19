# Product — the operating model

This directory is the **product operating model** for the Trading-Algo platform:
a standing team of four roles, a continuous evidence-graded backlog, and the
schemas we use to roll features out safely. It is the answer to "what should we
build next, why do we believe it, how will we know it worked, and how do we ship
it without breaking the book?"

Nothing here changes trading behaviour. It is the process layer that decides and
governs what the trading code becomes.

## Contents

| File | What it is |
|---|---|
| [`roles.md`](roles.md) | The four roles — Product Owner, Data Scientist, Chief Engineer, Algo Trader — their decision rights, vetoes, and critique lens |
| [`PROCESS.md`](PROCESS.md) | The continuous backlog loop, state machine, Definition of Ready/Done, RICE, invariant mapping, rollout discipline, cadence |
| [`backlog/backlog.json`](backlog/backlog.json) | The live backlog — every item researched, critiqued by all four roles, scored, with acceptance criteria and a rollout plan |
| [`ARCHITECTURE_REVIEW.md`](ARCHITECTURE_REVIEW.md) | The Architect + Chief Engineer sustainability review: shared foundations, prerequisite refactors, phased build order, invariant guards |
| [`backlog/build_plan.json`](backlog/build_plan.json) | Machine-readable build plan — every item sequenced into dependency-ordered phases behind 9 foundations |
| [`schema/backlog_item.schema.json`](schema/backlog_item.schema.json) | JSON Schema (draft 2020-12) for one backlog item |
| [`schema/rollout.schema.json`](schema/rollout.schema.json) | JSON Schema for a rollout plan |
| [`schema/build_plan.schema.json`](schema/build_plan.schema.json) | JSON Schema for the build plan |
| [`validate.py`](validate.py) | Zero-dependency validator + CI gate over the backlog *and* the build plan |

## Quick start

```bash
python product/validate.py          # validate the backlog (exit non-zero on failure)
```

`tests/test_product_backlog.py` runs the same validation under `pytest -q`, so a
malformed or under-specified item fails CI.

## The four lenses (see roles.md)

Every item is put through four adversarial lenses before it can ship:

- **Product Owner** — *"Is this the most valuable thing next, and what does the
  user's 'done' look like?"*
- **Data Scientist** — *"What's the evidence, what would falsify it, and what
  number proves it worked?"*
- **Chief Engineer** — *"Where does it plug in, which invariant could it break,
  and how do we turn it off?"*
- **Algo Trader** — *"Does it protect or grow the book, and what stops it hurting
  me live?"*

An item cannot leave `groomed` until all four have recorded a verdict — enforced
by `validate.py`.

## Where the product is now (2026-12-20)

The paper books run on Railway and anyone can see them at
<https://web-production-67da38ef.up.railway.app>. Matt's login adds the Runs page.
The website replaced the Mac app, which is retired. It is all paper money.

Matt's plan for the site has four pieces:

| Piece | Item | Status |
|---|---|---|
| 1. Foundation: on-time runs, one database, public site | F27 | live since 2026-12-19; first 10 live weekdays being checked |
| 2. Real-time: live prices on screen | F28 | proposed, not designed |
| 3. Research started from the site | F29 | proposed, not designed |
| 4. Chat with the books | F30 | proposed, not designed |

**Lost in the move until Matt adds two keys:** outside alerts (F12), so a failed job
shows only on the website and in the logs, and the backup source for US prices
(F14). How to add them: `../deploy/README.md`.

**Needs a decision from Matt:** whether the FX books keep trading without a proven
edge (F22). It is more pressing now, because the day trader finally runs every hour
and trades about four times as much.

## The backlog at a glance

19 items across seven epics, seeded from the open roadmap in
[`HANDOFF.md`](../HANDOFF.md), the bias research in
[`docs/research/COMBATING_BACKTEST_BIAS.md`](../docs/research/COMBATING_BACKTEST_BIAS.md),
and a file-grounded read of the codebase. Seven more (F20–F26, phase 5, all
`proposed` then) were added on 2026-10-13 from the live-book audit and what the
new book screens show going wrong. Four more (F27–F30, phase 6) were added on
2026-12-20 for the hosted website — see "Where the product is now" and the phase
list below. Highest-RICE items from the original 19:

| id | Title | Epic | RICE | Status |
|---|---|---|---:|---|
| F10 | Paper→live promotion gate + min-account-size check | risk-and-guardrails | 19.2 | in_progress |
| F12 | Drawdown circuit-breaker telemetry & alerting | risk-and-guardrails | 18.0 | in_progress |
| F16 | CI backtest regression gate | platform-and-ci | 16.0 | in_progress |
| F2 | Deflated Sharpe + PBO gate (equity) | statistical-validity | 14.0 | in_progress |
| F7 | Data-quality gate before signals | data-integrity | 10.0 | in_progress |
| F15 | Pre-trade ADV / liquidity cap | execution-quality | 9.6 | in_progress |
| F1 | Point-in-time constituents (kill survivorship bias) | data-integrity | 9.0 | in_progress |

The full list, evidence, four-role critiques, acceptance criteria and rollout
plans are in [`backlog/backlog.json`](backlog/backlog.json). **Statuses live there** — this table is a snapshot (all 19 items were
`in_progress` on 2026-12-20). RICE is recomputed
by the validator, so the ranking can't drift from its inputs.

## Are we building this sustainably?

Yes — and it's checked, not asserted. The whole backlog was run through the
Architect and the Chief Engineer ([`ARCHITECTURE_REVIEW.md`](ARCHITECTURE_REVIEW.md)),
producing a machine-readable [`build_plan.json`](backlog/build_plan.json) that
sequences all 19 items into **5 dependency-ordered phases behind 9 shared
foundations**. The key finding: four features are actually platform primitives
(F7, F11, F17, F18) and are built first; four prerequisite refactors (R1–R4)
collapse divergence that already exists before it spreads — most importantly
**R4**, which upgrades `test_consistency.py` from a text grep to numeric
weight/cost equality so invariant #3 (one weight function) can't be bypassed.

```
Phase 0 — Foundations & safety        F7  F16 F17 F18   (+ R1 R2 R3 R4)
Phase 1 — Statistical validity        F8  F2  F19
Phase 2 — Data integrity              F1  F13 F14
Phase 3 — Execution realism & capacity F6 F15 F11 F12 F9
Phase 4 — Live readiness & reporting  F3  F10 F4  F5
Phase 5 — Fixes found on the live books  F20 F21 F22 F23 F24 F25 F26   (added 2026-10-13)
Phase 6 — The website as a tool         F27 F28 F29 F30               (added 2026-12-20)
```

`validate.py` asserts every item is placed exactly once and no feature is
scheduled before something it depends on, so the plan can't silently rot as items
move.

## How this connects to the code

The backlog is grounded in the real codebase, not invented: F1 builds on the
existing `constituents.py` PIT mechanism; F2/F8 reuse the FX subsystem's
`forex/validation.py` and `forex/walkforward.py`; F3/F15 must route through
`strategy.compute_targets` (invariant #3); F10 hardens `execution_ibkr.py`; F12
wires the existing `config` drawdown breaker to a notification channel. See each
item's `evidence` and the Chief Engineer review for the exact plug-in points.
