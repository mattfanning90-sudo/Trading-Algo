# Railway trial: results

Trial: 2026-12-07 to 2026-12-18 (10 weekdays; the plan asked for at least 3). Checked 2026-12-19.
Plan: Task 19. Design: §5.7 step 3 and AC9.

**Result: every check passed.** Matt gave the go for the switch (Task 20) on 2026-12-19.

| Check | Needed | Found |
|---|---|---|
| Jobs start on time | within 10 min of the slot | all 250 started 1–20 s *early* (see Clock) |
| Day trader runs | 23 per weekday | 23 on each of the 10 weekdays |
| Job results | no failures | 250 of 250 ok, audit `pass` (230 daytrader, 10 equity, 10 fx) |
| Yahoo answers from Railway | yes | yes; 6 runs logged "Crumb fetch rate-limited (HTTP 429)" and still finished |
| Memory fits | under 8 GB | peak 591 MB worker, 388 MB web (`/sys/fs/cgroup/memory.peak`) |
| Audit: nothing new from hosting | none | Railway's and GitHub's books give the same findings (11 WARN, 5 INFO, 0 ERROR) |
| Way back | carries on from an export | yes (below) |
| Cost | measured | US$1.69 over 13.1 days, about **US$4 a month** |

`worker.history --since 2026-12-07` ends with `TRIAL PASS`. Its full output is in
`2026-11-14-railway-hosting-trial-runs.txt`, because the switch empties the run history.

Not covered: `swarm` and `monthly_report` run on the 1st of the month, so neither ran in the trial.
The daily check-ins the plan describes were not done; everything was read in one go on 2026-12-19
from the stored run history, which keeps every run and its log.

## What on-time running changed (same 10 weekdays)

| | Railway | GitHub |
|---|---|---|
| Day trader runs | 230 | 23 (one failed) |
| Days the FULL book recorded a value | 10 | 5 |
| Saved a half-finished ASX day | 0 | 2 of 10 runs (17 and 18 Dec) |

**Half-finished ASX days: confirmed.** GitHub started at 12:51 and 11:51 Sydney time on 17 and
18 December, while the ASX was open, and saved that day's price as if the day had ended. The
18 December value (ASX sleeve A$25,005.31) was not corrected by the next run. Re-run with
`python scripts/check_asx_partial_bars.py --since 2026-12-07`. Railway runs at 08:30 Sydney time,
before the ASX opens.

**The day trader trades far more when it runs every hour.** From the same start (A$9,994.80, 292
trades): Railway made 817 more trades and stood at A$9,684.77 (−3.1%); GitHub made 189 and stood at
A$9,811.58 (−1.8%). Ten days is not evidence about the strategy, but the switch does mean about
four times the trading.

The trial books are thrown away at the switch; they test the hosting, not the strategy.

## The way back, rehearsed

Exported the trial books from Railway, then ran GitHub `main`'s own code on a scratch copy with no
database: `paper_trade --account full`, `forex.paper --account matt`, `verify`. All exited 0 with no
traceback. It was a Saturday, so the run proves the books load and carry on, not that new trades
are placed.

## Watch

- **Clock.** The worker's clock was 20.6 s ahead of the database's, growing about 1.6 s a day since
  the 6 December deploy. Harmless at this size. Check it again after the switch redeploys the worker.
- **Spending limit.** The Railway workspace has a US$25 hard limit shared by five projects
  (US$10.96 in the last full period). If the total ever reached it, the worker could stop too.
