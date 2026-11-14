# Railway hosting — piece 1: the foundation

**Status:** v4: approved v2, plus public visitor pages and Matt's viewing-only login (2026-11-14), awaiting his OK on the change
**Date:** 2026-11-14
**Owner:** Matt Fanning
**Branch:** `feat/railway-hosting` (worktree `~/Trading-Algo-railway`)

## 1. Intent

**What Matt asked for (his words, 2026-11-14)**
- "I want to move and host this on Railway."
- Why: "more realtime - better website hosting and interactivity in the future. i
  want this to be an actual tool in the future, and i want to begin to do cooler
  stuff with it like research, chats - PostGres"
- "let's build the website using the mac app screens"

**The measured problem behind "more realtime".** GitHub's scheduler is the
bottleneck today, before any data feed:

| Job (workflow) | Scheduled (UTC) | Actually started, last 4 scheduled runs |
|---|---|---|
| Equity books (`paper-trade.yml`) | 21:30 weekdays | 01:23–03:43 the next day (≈4–6 h late) |
| FX books (`fx-paper.yml`) | 23:00 weekdays | 02:40–04:33 the next day (≈3½–5½ h late) |
| Day trader (`day-paper.yml`) | hourly, 23 runs per weekday | **2–4 runs per weekday** every weekday since 4 Nov |
| Swarm breeding (`fx-swarm.yml`) | 02:00 on the 1st | 05:30–09:53 |

Source: `gh run list --workflow <file>`, read 2026-11-14. The home screen's own
job checker (`trading_algo/home/jobs.py` on `feat/mac-dashboard`) measured the
same pattern over 500+ runs (median ~80 min late, worst ~8 h; day trader 2–6 of 23).

**The bigger picture: four pieces, this document is piece 1 only**
1. **Foundation (this design):** the books run on Railway on time, Postgres is
   where everything lives, and a public website shows the Mac app screens.
2. Real-time: live prices on screen and/or more frequent decisions (the second
   is a strategy change and gets backtested first; see `obsidian/Infrastructure/24-7 Trading.md`).
3. Research from the website.
4. Chat.

Piece 1 is shaped so 2–4 plug in later: an always-running worker (for live
prices), Postgres as the one store (for research and chat to query), and a
web service that can grow.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. Every scheduled book run happens on Railway, on time.
- G2. Postgres is the single source of truth for every book and everything the
  website shows.
- G3. A website on Railway with two levels of access:
  - **Visitors (no login):** the Mac app screens (Midnight home screen and book
    screens) and today's terminal dashboard as the "classic" view.
  - **Matt (one login):** everything visitors see, plus a "Runs" page listing
    every scheduled run.

  Matt, 2026-11-14: "it doesn't need a password as it's just paper and i want
  to share it with people", then "what about a visitor page option and one for
  me to log into".
- G4. Nothing about the strategy changes. Same commands, same UTC schedule, same
  costs, same decisions given the same data. Only *where* and *how punctually*
  it runs changes.
  - **Known, accepted difference (Matt, 2026-11-14: "we need more accurate"):**
    running on time changes which prices some runs see. GitHub's late equity
    runs (01:23–03:43 UTC) likely valued the ASX sleeve on a half-finished
    trading day (`paper_trade.py:1099` treats the newest bar as today). At
    21:30 UTC every market is closed and every bar is final. FX at 23:00 sees a
    different daily bar than at ~03:00. The trial (5.7 step 3) confirms whether
    the half-day pricing really happened and records the answer.
- G5. Nothing can be lost: Railway's own daily database backups, plus a nightly
  export of every book to `state/` in git (today's format), plus a rehearsed way
  back to GitHub.
- G6. Run history stays visible. Each run is recorded with its outcome (this
  replaces GitHub's run list), and alerts go out through the same webhook as today.

**Non-goals (later pieces or never)**
- Live prices or more frequent trading (piece 2). Research or chat (pieces 3–4).
- Logins for anyone but Matt, and anything the login lets him *do* (re-run a
  job, research, chat). Piece 1's login is for viewing only; actions are
  designed with pieces 3–4. Nothing in the
  database layout may make adding user accounts later anything more than adding
  a table and a column.
- Moving the tests (`ci.yml`) or the heavy research jobs (`backtest.yml`,
  `fx-train.yml`, `fx-policy-sweep.yml`, permutation tests) off GitHub. They
  stay on GitHub Actions as they are.
- A new web framework (FastAPI, React). The existing simple built-in Python web
  server stays; changing it waits until research or chat needs it.
- Live broker trading (IBKR). Paper only.
- Changing any strategy setting, schedule time or universe.

**Anti-goals (would be a failure even if it "works")**
- Two places writing the books at once. GitHub and Railway must never both be
  owner; the books would silently drift apart.
- The website showing an old snapshot as if it were live (for example the
  `state/*.json` files that are in git getting baked into the container image).
- The database reachable from the internet.
- The website able to change a book, or anything else. It is a public,
  read-only window: no route accepts a write, and its database login can only
  read.
- Visitors able to make the site download market data on every visit. Today
  the classic view downloads every region's prices on each refresh
  (`paper_trade.py:194` `data.load_region(region, cfg.START, use_cache=False)`),
  and an open tab refreshes every 5 seconds (`static/app.js:3750`). A few
  visitors could get Railway blocked by Yahoo, which could also break the
  trading runs.
- The site revealing a secret (a token, the database address, an API key) in
  any page or API response.
- Losing any book history, or a strategy change slipping in under cover of the move.

## 3. Constraints

- The six invariants in `CLAUDE.md` hold unchanged (no lookahead, costs always
  on, one weight function, whole shares, synthetic ≠ performance, local
  currency per sleeve).
- `pytest -q` must keep running offline on a laptop with no Postgres. SQLite
  stays the local and test store; Postgres is used when `DATABASE_URL` is set.
- Standing rule (Matt, 2026-10-09; Mac dashboard design §2): every stored-data change ships
  with a forward and a backward migration, a backup taken first, and a restore
  that has actually been tested. Expand first, contract later.
- Small, focused changes: one seam, not edits scattered across call sites.
- The repo is public. No secret goes in it; the `detect-secrets` CI gate stays.
- Railway facts (docs read 2026-11-14): scheduled jobs run in UTC, at least 5
  minutes apart, and a run is skipped if the previous one is still going; each
  service can have only one volume (disk), so two services cannot share files;
  database volumes get daily backups kept 6 days (weekly kept 27, monthly 89).
- Today's live books get **all** prices from Yahoo (crypto included; the
  default source in `forex/feeds.py` `resolve_source` is `"yahoo"` and no
  workflow passes `--source`). Binance's block on US addresses does not apply.
- The Mac screens live on `feat/mac-dashboard` (worktree
  `~/Trading-Algo-mac-dashboard`), 56 commits ahead of `main`, not on GitHub,
  with commits made today. Built: the home screen (B1) and the data side of the
  book screens (plan `docs/superpowers/plans/2026-10-14-book-screens-phase1.md`
  Tasks 1–12). **Not built:** the book screen pages themselves (Tasks 13–15;
  `static/screens/book_overview.js` and `book_positions.js` are one-line
  placeholders). Another session may be working on it now.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | One Railway service runs the website and the schedule together, plus Postgres | Cheapest, fewest parts. A crashed or memory-hungry run (the nightly FX job trains models) takes the website down with it. |
| **B** | **Three services: website, worker, Postgres** | Website stays up whatever a run does; the always-running worker is the base for live prices (piece 2); Postgres is how the two share data. Costs two always-on processes. |
| C | One Railway scheduled job per GitHub workflow | Closest copy of today; pay only while running. Every run starts cold (reload Python, re-download prices), 5-minute floor, nothing always-on for piece 2 — so piece 2 would redo this. |
| — | Keep GitHub as the clock, point it at a Railway database | Dropped: does not fix the lateness, and the database would have to be open to the internet. |

**Matt picked B (2026-11-14).** Matt also decided the website uses the Mac app
screens (2026-11-14).

## 5. The design

Calls marked *(my call)* were made by Claude and are open to Matt's correction.

### 5.1 Railway layout
- One Railway project, `trading-algo`, with three services: `web`, `worker`,
  and Railway's Postgres. `web` and `worker` are built from the same image with
  different start commands.
- Region: US West *(my call: GitHub's runners are in the US, so Yahoo access
  stays as close as possible to today's proven conditions; still reasonable
  from Australia for a website).*
- Postgres is reachable only on Railway's private network, never through a
  public address.
- Image: Python 3.11 slim, `tzdata` installed (the engines call
  `ZoneInfo("Australia/Sydney")`, which fails without it), runtime
  dependencies only (today `requirements.txt` also installs pytest/ruff), plus
  a Postgres driver. A `.dockerignore` excludes `state/`, so no saved book file
  can end up inside the image.

### 5.2 Postgres as the one store (one seam in `storage.py`)
- `storage.py` gains a backend switch: Postgres when `DATABASE_URL` is set,
  otherwise today's SQLite + files, unchanged.
- Everything the books and the website read or write goes through `storage`,
  not through file paths. Today about 18 modules touch `state/` directly
  (`paper_trade`, `fx_book`, `evolve`, `champions`, `permtest`, `run_backtest`,
  `verify`, `swarm_view`, `registry`, `overview`, `backtest_store`, `fx_api`,
  `api`, `book_inputs`, `state_repair`, `forex/run_backtest`, `home/__main__`;
  counted on `feat/mac-dashboard`). They move onto a small set of storage
  calls: list books, load/save a book, read/write a named document, append to
  the experiment ledger. In file mode those calls map to today's files; in
  Postgres mode they map to tables.
- What lives in Postgres:
  - `books`: one row per account (today's `books` table, now in Postgres). The
    book is stored as Postgres `json`, which keeps the text exactly as written.
    `jsonb` would re-sort the keys, and the engines may rely on key order.
    *(Changed in the plan, 2026-11-14.)*
  - Named documents: champions, swarm logs, FX backtest caches, the equity
    backtest cache, permutation-test results.
  - `job_runs`: one row per run (job, the scheduled slot it serves, start, end,
    outcome, audit verdict, the last part of its log).
  - Run manifests and the experiment ledger stay as files. Only research
    backtests off Railway write them, and nothing on Railway reads them.
    *(Changed in the plan, 2026-11-14.)*
- In Postgres mode nothing under `state/` is read or written, and the
  JSON-alongside-the-database copy stops (the BACKLOG item "SQLite the sole
  source of truth" is done for Postgres mode). File mode keeps both, so nothing
  changes locally or in tests.
- Who owns which document *(my call, from the builder check)*:
  - **Worker-owned** (written by the scheduled jobs): books, champions, swarm
    logs, FX backtest caches, `job_runs`. Postgres is their source of truth.
  - **Git-owned** (produced off Railway): the equity backtest cache
    (`backtest.yml`), permutation-test results (committed by hand), run
    manifests and the experiment ledger (research runs). The worker imports
    these from `main` when they change and never writes them back, so the
    nightly export cannot overwrite them (no second writer).
- Locking: when on Postgres, `account_lock` uses a Postgres advisory lock (a
  lock held by the database, so it works for any process that connects), not a
  file lock. Manual runs therefore stay safe alongside the scheduler.
- The website connects with a database login that can only read *(my call:
  this makes "the website can't change anything" a database rule, not just a
  code habit, which matters more now the site is public).*
- Adding user accounts later = a `users` table plus an owner column on
  `books`. Nothing here may block that.

### 5.3 The worker
- One long-running process that runs the existing jobs as separate
  `python -m ...` subprocesses, so one job crashing or running out of memory
  cannot take the worker down *(my call)*.
- Its timetable is copied exactly from the five scheduled workflows that read or write the books
  today, with the same UTC times and the same commands in the same order:
  - `paper-trade.yml`: equity books, 21:30 weekdays, including init-if-new.
  - `fx-paper.yml`: FX books, 23:00 weekdays. Init, best-effort retrain, the
    `--champions --ml` cycle, the four backtest-cache refreshes, then audit.
  - `day-paper.yml`: day trader, hourly at :07, hours 0–22, weekdays.
  - `fx-swarm.yml`: swarm breeding and champion gate, 02:00 on the 1st.
  - `monthly-report.yml`: monthly report, 03:00 on the 1st.

  The steps that publish to GitHub Pages and commit to git are not copied (see
  5.5 and 5.6).
- After each book-writing job: the audit runs and its verdict is recorded in
  `job_runs`; alerts go through `notifications` / `ALERT_WEBHOOK_URL` as today.
  The audit never stops a run from saving its work (same rule as the workflows
  today).
- No overlap: a job does not start while the same job is still running.
- Catch-up after a restart (deploys restart the worker): on start, a daily or
  monthly job whose slot passed in the last 6 hours with no recorded run for that
  slot runs once. Hourly runs are not caught up; the next hour comes anyway
  *(my call)*.
- Only one scheduler, ever: the worker takes a Postgres "leader" lock before
  scheduling, so the brief overlap while Railway swaps an old deployment for a
  new one cannot run a job twice.
- The market-data cache sits on the worker's own disk and survives between runs
  (better than GitHub, which restored it from a cache each run). Losing it on a
  redeploy only means one slower run.
- Trained models do **not** carry over between nights: the nightly FX job
  clears them before retraining, so a failed retrain falls back to the
  technical agents exactly as on GitHub, where models are never kept
  (`.gitignore:32` `trading_algo/forex/models/*.json`) *(my call, from the
  builder check: a warm worker silently reusing yesterday's model would be a
  behaviour change).*
- Before a run's log is stored or printed, the worker replaces the value of any
  secret-holding environment variable with `[redacted]`. Matt's Runs page shows
  these logs.
- Manual and admin work (import, export, `state_repair`, an off-schedule run)
  happens inside the worker through Railway's shell (`railway ssh`), never
  from a laptop. That keeps the database off the internet *(my call)*.

### 5.4 The website
- The existing built-in Python web server, listening on `0.0.0.0:$PORT`.
- **Public for visitors (Matt, 2026-11-14).** Anyone with the link sees the
  home screen, the book screens and the classic view, without logging in.
- **Matt's login, for viewing only *(what it unlocks is my call)*.** It unlocks
  a "Runs" page: every scheduled run with its time, how late it started, how it
  ended, the audit verdict and its log. Times are shown in Sydney time with UTC
  alongside.
  - One password (Railway variable `SITE_PASSWORD`, set by Matt himself) on a
    login page. A signed session cookie (HttpOnly, Secure, SameSite=Lax; secret
    in `SESSION_SECRET`). Changing either value logs everyone out.
  - A small "Sign in" link in the page footer; visitors never need it.
  - If the two variables aren't set, the Runs page doesn't exist (404) and the
    rest of the site works as normal.
  - Logs are cleaned of secrets by the worker before they're stored (5.3).
- **Going public is deliberate.** The start command passes `--public`. Without
  it, binding to anything but this machine still refuses to start, so a laptop
  run can't accidentally expose itself *(my call: keeps today's local safety
  guard, `server.warn_if_public_bind`)*.
- **Read-only.** The server answers reading requests only (GET, HEAD). The one
  exception is submitting the login form (POST `/login`). Any other write
  request (POST, PUT, DELETE) gets "not allowed". Its database login can
  only read (5.2).
- **Prices are shared, not per visitor** *(my call)*. The website downloads
  market data at most once every 15 minutes per book, however many people are
  looking; every visitor in between gets the saved copy. 15 minutes matches
  both Yahoo's own delay and the book screens' existing `live_marks.py`
  (`ttl=900`).
- **No secrets in responses.** No page or API response may contain the value of
  any environment variable holding a secret, token, password or database
  address.
- Pages: the Midnight home screen as the landing page, the book screens as they
  land from `feat/mac-dashboard`, and today's terminal dashboard as the
  "classic" view.
- `/healthz` touches neither the database nor market data. Railway's health
  check uses it.
- The home screen on the web reads job health from `job_runs`, not from
  GitHub's run list. The "sync from GitHub" step is skipped because the database
  is always current. The home screen's "new since you last looked" marker
  (`home/seen.py`) is left out on the website for now. On a shared site it
  would have to be per visitor, which is a later nicety *(my call)*.

### 5.5 Backups and history
- Railway's Postgres backups: daily, weekly and monthly all switched on.
- Nightly export: after the FX nightly run, the worker writes every
  worker-owned book and document back out in exactly today's format and
  commits it to `main` (one commit a day, `[skip ci]`). "Today's format" means
  the JSON files **and** the two SQLite files (`state/paper_books.db`,
  `state/fx_books.db`). The books load SQLite first and fall back to JSON only
  when there is no row (`paper_trade.py:77`
  `state = storage.db_load(_db_path(), account)`; `forex/fx_book.py:99` the
  same). An export without them would leave stale rows in git, and a return to
  GitHub would silently roll every book back to switch day. Every GitHub run
  already commits these files today, so this is no new kind of commit. This
  keeps:
  - git history as the long-term record;
  - an off-Railway copy;
  - the Mac app's GitHub sync working (daily instead of per run);
  - a way back to GitHub.

  It needs a GitHub token limited to writing this one repo's contents *(my
  call)*.
- Exports include `job_runs`, so the run history also lives in git.

### 5.6 GitHub after the move
- The schedules in the five book-writing workflows are removed and the
  workflows disabled. Restoring them is the rollback path (5.7).
- The tests and the heavy research jobs stay as they are.
- GitHub Pages **stays public (Matt, 2026-11-14)**. Everything
  `scripts/build_site.sh` publishes today is kept: terminal views, FX
  candlestick pages with "why" callouts, How it works, the walkthrough and the
  news section. The site-building steps move out of the book workflows into one
  small GitHub job that rebuilds the site from the nightly export, once a day.
  - The trigger is the builder's choice. Note that the export commit carries
    `[skip ci]`, which suppresses push triggers.
  - `NEWS_API_KEY` stays a GitHub secret for this job.
  - The site must say how old its data is, so it never passes a day-old copy
    off as live.
- `backtest.yml` writes `state/backtest_equity.json` today. After the move the
  worker imports that file into Postgres when it changes on `main`, so the
  website's backtest tab stays fed *(my call; the builder may choose a
  different route, but the website must never show a stale backtest silently)*.

### 5.7 Moving over, and the way back
1. **Backup first.** Tag `main` as `pre-railway`. Its `state/` is the backup.
2. **Two-way conversion, tested.** `storage import` (files → Postgres) and
   `storage export` (Postgres → files). Test: import `main`'s `state/`, export
   it, compare. Every book and document must come back equal (same JSON), and
   the exported SQLite files must load the same books as the JSON.
3. **Trial week.** Railway runs in trial mode against its own copy of the books
   for at least 3 weekdays while GitHub stays owner. In trial mode alerts are
   switched off and nothing is committed to git. The trial books are thrown
   away afterwards; their timing differs from GitHub's, so they are a test of
   the hosting, not a second book. The trial must show:
   - every job starts within 10 minutes of its slot, and the day trader gets
     all 23 weekday runs;
   - Yahoo answers from Railway;
   - memory fits;
   - the audit finds nothing new that comes from the hosting;
   - the measured Railway cost, turned into a monthly estimate.
4. **Switch over (Matt's go):** disable the five workflows and remove their
   schedules; wait for any run in progress; import `main`'s latest `state/` into
   a clean Postgres; check every book against `main`; start the worker as owner.
5. **Way back (rehearsed during the trial, before the switch):** stop the
   worker → `storage export` → commit `state/` to `main` → re-enable the
   workflows. Rehearsal: run one daily cycle locally against the exported files
   and confirm it carries on without errors.

### 5.8 The Mac app: retired (Matt, 2026-11-14)
The website replaces it. Piece 1 makes no changes to the Mac app.
- After the switch its job-health panel will show every job as missed. That is
  expected, not a fault.
- Deleting its code (`trading_algo/home/` launcher, GitHub sync, pywebview
  window) is a separate decision.
- The website still uses the parts it needs from that branch: the screens
  (`static/home.*`, `blocks.js`, the book screens), the data behind them
  (`dashboard/home.py`, `book_*`), and the "already seen" logic, which moves
  into the database (5.4).

## 6. Acceptance criteria

- AC1. With `DATABASE_URL` unset, `pytest -q` passes offline and
  `python -m trading_algo.ci_regression --check` is green: nothing changes for
  local use.
- AC2. The storage tests run against both backends and pass on both (Postgres
  tests skip cleanly when no Postgres is available, and run in CI).
- AC3. Importing `main`'s `state/` and exporting it again gives equal JSON for
  every book and document, and `paper_trade.load_state` / `fx_book` load the
  same book from the exported SQLite files as from the exported JSON.
- AC4. In Postgres mode, a full synthetic daily cycle reads and writes nothing
  under `state/` (proven with an empty, read-only state directory). The image
  contains no `state/` directory.
- AC5. The worker's timetable equals the five workflows' schedules and command
  order (tested against a saved copy of today's workflow files).
- AC6. The website:
  - serves every visitor page with no login;
  - shows the Runs page only after a correct login; a wrong password is
    refused; the cookie has the HttpOnly, Secure and SameSite flags; changing
    the password ends every session;
  - refuses to start on a public address without `--public`;
  - answers any POST, PUT or DELETE with 405;
  - lets 10 visits to the classic view within 15 minutes cause at most one
    market-data download per region;
  - never puts the value of a secret-holding environment variable in any
    response.
- AC7. The website's database login cannot write anything: a test insert into
  every table fails.
- AC8. Two workers started together: only one schedules, and no job runs twice
  for the same slot.
- AC9. The trial in 5.7 step 3 passes all of its checks, and the way back in
  step 5 has been rehearsed, before Matt is asked for the switch.
- AC10. After the switch, the nightly export commit lands on `main` every
  weekday, and its `state/` equals a fresh export from Postgres.

## 7. Decided by Matt after the builder check (2026-11-14)
- **Public site:** stays public, rebuilt daily from the nightly export (5.6).
  Matt: "public fine".
- **Mac app:** retired; the website replaces it (5.8). Matt: "decline mac app".
- **On-time runs change some results:** accepted as a known difference (G4).
  Matt: "yes ok we need more accurate".
- **Visitor pages plus Matt's login (later the same day):** "what about a
  visitor page option and one for me to log into then", then, on the login
  being for viewing now with actions in pieces 3–4: "yes sounds ok". 5.4 records
  what the login unlocks (my call: the Runs page).
- **No login; the Railway site is public (after the design was approved,
  2026-11-14).** Matt: "it doesn't need a password as it's just paper and i want
  to share it with people". This changes G3, 5.4, AC6 and AC7, and adds two
  anti-goals: per-visit market-data downloads, and secrets in responses.

## 8. Left to the builder
- Module and file names; table definitions; the Dockerfile and Railway config.
- How the worker matches times (a small hand-written matcher or a small
  library), as long as AC5 is tested.
- How the ~18 file readers move onto the storage seam (one seam, small diffs).
- Log retention in `job_runs`.
- Build order, within one rule: storage, worker and Railway setup can start on
  `main` now; the website step builds on `feat/mac-dashboard` once its Tasks
  13–15 land, and ships first with the home screen and the classic view if the
  book screens are not ready.
