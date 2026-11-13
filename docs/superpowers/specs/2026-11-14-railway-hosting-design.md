# Railway hosting — piece 1: the foundation

**Status:** draft, awaiting Matt's approval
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
   where everything lives, and a private website shows the Mac app screens.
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
- G3. A private website on Railway, behind a login, that shows the Mac app
  screens (Midnight home screen and book screens), with today's terminal
  dashboard still reachable as the "classic" view.
- G4. Nothing about the strategy changes. Same commands, same UTC schedule, same
  costs, same decisions given the same data. Only *where* and *how punctually*
  it runs changes.
- G5. Nothing can be lost: Railway's own daily database backups, plus a nightly
  export of every book to `state/` in git (today's format), plus a rehearsed way
  back to GitHub.
- G6. Run history stays visible. Each run is recorded with its outcome (this
  replaces GitHub's run list), and alerts go out through the same webhook as today.

**Non-goals (later pieces or never)**
- Live prices or more frequent trading (piece 2). Research or chat (pieces 3–4).
- Logins for other people. Piece 1 has one login, Matt's. Nothing in the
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
- The website able to change a book. It is read-only towards the books.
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
  - `books`: one row per account, the book as JSONB (today's `books` table, now
    in Postgres).
  - Named documents: champions, swarm logs, FX backtest caches, the equity
    backtest cache, permutation-test results, run manifests.
  - The experiment ledger (append-only rows).
  - `job_runs`: one row per run (job, the scheduled slot it serves, start, end,
    outcome, audit verdict, the last part of its log).
  - Website memory (for example the home screen's "already seen" marker, today a
    file from `home/seen.py`).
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
- The website connects with a read-only database login that can write only the
  website-memory table *(my call: makes "the website can't change a book" a
  database rule, not just a code habit).*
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
- Manual and admin work (import, export, `state_repair`, an off-schedule run)
  happens inside the worker through Railway's shell (`railway ssh`), never
  from a laptop. That keeps the database off the internet *(my call)*.

### 5.4 The website
- The existing built-in Python web server, listening on `0.0.0.0:$PORT`.
- Pages: the Midnight home screen as the landing page, the book screens as they
  land from `feat/mac-dashboard`, and today's terminal dashboard as the
  "classic" view.
- Login: one password (Railway variable `SITE_PASSWORD`) entered on a login
  page; a signed session cookie (HttpOnly, Secure, SameSite=Lax, secret in
  `SESSION_SECRET`). Every page and `/api` route except the login page and
  `/healthz` requires it *(my call over browser pop-up "basic auth": it can log
  out and suits later chat/research pages)*.
- `/healthz` touches neither the database nor market data. Railway's health
  check uses it.
- The home screen on the web reads job health from `job_runs`, not from
  GitHub's run list, and stores "already seen" in the database. The "sync from
  GitHub" step is skipped because the database is always current.
- Prices: the book screens' background price fetch (`live_marks.py`) runs as
  built. Its cache lives in the web container and is lost on redeploy, which
  is acceptable.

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
- GitHub Pages: **pending Q1 in section 7.** Whatever happens, it must never
  show a frozen copy as if it were current.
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

### 5.8 The Mac app *(open — see 7)*
After the move, the Mac app still reads books from `main` (daily instead of per
run), but its job-health panel reads GitHub's run list, which would show every
job as missed.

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
- AC6. Without a valid session, every page and `/api` route except login and
  `/healthz` refuses. A wrong password is refused. The cookie has the HttpOnly,
  Secure and SameSite flags.
- AC7. The website's database login cannot write a book (a test write fails).
- AC8. Two workers started together: only one schedules, and no job runs twice
  for the same slot.
- AC9. The trial in 5.7 step 3 passes all of its checks, and the way back in
  step 5 has been rehearsed, before Matt is asked for the switch.
- AC10. After the switch, the nightly export commit lands on `main` every
  weekday, and its `state/` equals a fresh export from Postgres.

## 7. Open for Matt
Raised by the builder check (2026-11-14). Each one changes what gets built.

- **Q1. The public site.** Today `scripts/build_site.sh` publishes more than
  the terminal view: the FX candlestick pages with "why" callouts, How it
  works, the walkthrough, and the news section. It is public, so anyone with
  the link can see it (the partner's FX book included). 5.6 currently replaces
  it with a link page. Options:
  - **(a)** Keep it public, rebuilt once a day from the nightly export by a
    small GitHub job: nothing lost, no porting, no new exposure since the repo
    is public anyway. *(Recommended.)*
  - **(b)** Drop it: everything goes private behind the one login.
  - **(c)** Port those pages into the Railway site: most scope.
- **Q2. The Mac app.** After the move its job-health panel would show every job
  as missed. Options:
  - **(a)** Turn the Mac app into a window onto the Railway site: one set of
    screens, always live, no GitHub sync. *(Recommended.)*
  - **(b)** Keep its own data path and read run history from the nightly
    export (up to a day old).

  Either way the change touches `feat/mac-dashboard`, which another session is
  editing now, so it waits until that work lands.
- **Q3. Running on time changes which prices some runs see.**
  - The equity run treats the newest bar as today (`paper_trade.py:1099`
    `today = prices.index[-1].strftime("%Y-%m-%d")`). GitHub's late equity runs
    (01:23–03:43 UTC) landed during the next ASX trading day, so they **likely**
    priced the ASX sleeve on a half-finished day. At 21:30 UTC every market is
    closed and every bar is complete. This is likely, not yet confirmed; the
    trial will confirm it.
  - FX at 23:00 sees a different daily bar than it did at ~03:00.

  This is a correction, not a strategy change, but it does change results. The
  question: record it as a known, accepted difference? *(Recommended.)*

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
