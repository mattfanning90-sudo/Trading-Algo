# Railway runbook: Trading-Algo piece 1

Written for Matt and for whoever operates the Railway setup (usually Claude). It covers how the
project was set up, the trial, the switch from GitHub, and the way back. Design:
`docs/superpowers/specs/2026-11-14-railway-hosting-design.md`. Plan: Tasks 18–20 in
`docs/superpowers/plans/2026-11-14-railway-hosting-piece1.md`.

## Go decisions

| Date | Matt's words | What it covers |
|---|---|---|
| 2026-12-06 | "set it up" | Task 18: create the Railway project in trial mode (paid resources). |
| 2026-12-19 | "Do it all yourself" | Task 20, the switch: push and merge to `main`, turn off the five GitHub book jobs, replace the trial books with the real ones, bring in PR #108's screens, go live. Also the push credential, Tiingo key and backups choice. |

## What exists (created 2026-12-06)

- **Project** `trading-algo` (ID `0445be08-4079-4593-839f-82705177cc26`), environment `production`,
  in the workspace "mattfanning90-sudo's Projects".
- **Services**, created from `.railway/railway.ts` with `railway config apply`, all in region
  `us-west2` (US West):
  - `postgres`: the database, with a 5 GB volume (instance `50310d84-d0cb-4555-9629-7d983b65406b`).
    **It has no public address**: `railway tcp-proxy list --service postgres` lists none, so
    nothing outside Railway's private network can reach it. Its main user is a superuser (checked).
  - `worker`: start command `tini -- python -m trading_algo.worker`; restart policy Always;
    draining time 1800 s (how long a stopping worker may finish its job before it is killed).
  - `web`: start command `tini -- sh deploy/start-web.sh`, health check `/healthz`; restart policy
    On failure.
  - Both: watch paths `trading_algo/**`, `deploy/**`, `.railway/**`, `Dockerfile`,
    `requirements.txt`, and **never** `state/` (so the nightly state commit can't restart the worker).
- **Variables** (names only; values are never written down here):

  | Service | Variable | Set by | Value |
  |---|---|---|---|
  | worker | `DATABASE_URL` | project file | reference to the database, main user |
  | worker | `WORKER_MODE` | Claude | `live` since the switch (`trial` before it) |
  | worker | `WEB_DB_PASSWORD` | Claude | generated, 32 random bytes |
  | web | `DATABASE_URL` | Claude | `postgresql://web_ro:${{worker.WEB_DB_PASSWORD}}@${{postgres.PGHOST}}:${{postgres.PGPORT}}/${{postgres.PGDATABASE}}` (the read-only login) |
  | web | `SESSION_SECRET` | Claude | generated, 32 random bytes |
  | web | `SITE_PASSWORD` | Claude | generated, 24 random characters, never displayed (Matt reads it himself, below) |
  | worker | `GITHUB_DEPLOY_KEY_SECRET` | Claude, at the switch | base64 of the private half of the nightly-push key (below) |
  | worker, web | `TIINGO_API_SECRET` | Matt, when he wants it | not set (see below) |
  | worker | `ALERT_WEBHOOK_URL` | Matt, when he wants it | not set: until it is, the worker sends **no outside alerts**. Slack, Discord and ntfy.sh addresses all work |
  | worker | `GITHUB_TOKEN` | nobody | unused (the key wins if both are set) |

  The project file declares every one of these as `preserve()`, so a later `railway config apply`
  never wipes or overwrites them. Service names in `${{…}}` references are **lowercase**
  (`postgres`, `worker`), matching the project file.

**Matt's site password**, read in your own terminal (it is never shown in chat):
`cd ~/Trading-Algo-railway && railway variables --service web --kv | grep SITE_PASSWORD`.
To change it, `railway variables --service web --set SITE_PASSWORD=…` (16+ characters); that
also signs out every session.

## Settings: all done from the command line (2026-12-06)

The original plan had Matt click through six dashboard settings. They were done from the command
line instead, and what was found along the way:

- **The project file is the single record.** `railway config apply` resets any setting the file
  doesn't declare, including restart policy, draining time and watch paths. So all three are
  declared in `.railway/railway.ts` (the SDK's `build` / `deploy` / `regions` fields).
  `railway config plan` printing "already up to date" is the check that Railway and the file agree.
  The file does not set a builder: Railway finds the `Dockerfile` itself, and a declared builder
  never stopped showing as a pending change.
- **tini has to be named in the start command.** Railway's start command replaces the image's
  ENTRYPOINT, so with the plain command `/proc/1/comm` read `python`. Both start commands now begin
  with `tini --`, and the check reads `tini`.
- **Scheduled backups need a Railway Pro workspace.** Railway refused them on this plan. That is
  fine for the trial: its books are copies seeded from GitHub `main`, and GitHub still runs the
  real books. Decided at the switch: no Pro for now. The nightly export to GitHub (`gitsync`) is
  the off-Railway copy, so at worst one day of paper trades is lost. Pro can be added any time.
- **Tiingo key not set.** The GitHub secret can't be read back, so the trial runs on Yahoo only,
  which also tests that Yahoo answers from Railway. It did for all 250 trial runs, so the switch
  went ahead without it. To add it, set `TIINGO_API_SECRET` on `worker` and `web`.
- **Region** `us-west2` and one replica each were set before any data was loaded.

## Trial (Task 18 steps 5–6, then Task 19)

Run from `~/Trading-Algo-railway` (linked to the project):

```bash
railway config plan                       # expect: "already up to date"
railway up --service worker --ci          # build + deploy the worker from this folder (nothing pushed to GitHub)
railway logs --service worker              # expect: "leader acquired; mode=trial; jobs=…", "next: … UTC"
                                           # on a redeploy, "waiting for the previous worker to stop" comes first:
                                           # the old worker exits within seconds of its stop signal, then the new one leads
railway ssh --service worker -- cat /proc/1/comm                      # expect: tini (named in the start commands — Railway replaces the image ENTRYPOINT)
railway ssh --service worker -- python -c "import os,psycopg;c=psycopg.connect(os.environ['DATABASE_URL']);print(c.execute('select rolsuper from pg_roles where rolname=current_user').fetchone())"   # expect: (True,)
railway ssh --service worker -- python -m trading_algo.worker.gitsync bootstrap --replace   # seed the trial books from GitHub main
railway up --service web --ci
railway domain --service web               # the public address
```

Checks:
- `curl -fsS https://<domain>/healthz` prints `ok`.
- `/api/overview` returns 200, and a POST to it returns 405.
- `/api/runs` returns 401 until you sign in.

### Done 2026-12-06 (Sunday, 11:00–11:10 UTC)

- **Worker** redeployed with tini; `/proc/1/comm` reads `tini`; logs show the old worker exit on its
  stop signal and the new one take the lock: "leader acquired; mode=trial", "next: daytrader at
  2026-12-07 00:07 UTC".
- **Books seeded** with the plain `gitsync bootstrap` (no `--replace`: the three tables held 0 rows,
  checked first, so there was nothing to back up or empty). Loaded `{'books': 8, 'docs': 14}` from
  `main` at commit `5adfda6` (2026-12-05 04:10 UTC). An export of the database compared identical
  to that commit's `state/` (`state_io compare`, exit 0).
- **Website** at **https://web-production-67da38ef.up.railway.app**; `/proc/1/comm` reads `tini`.
  `/healthz` → `ok`; `/` and `/api/overview` → 200 with all 8 books; POST or DELETE → 405;
  `/api/runs` → 401; `/runs` → 303 to the sign-in page; `/login.html` and `/runs.html` → 404.
  Signing in with `SITE_PASSWORD` → 303 to `/runs` and `/api/runs` → 200; a wrong password →
  `/login?failed=1`.
- **Full test suite** on this branch (Postgres): 1873 passed, 1 expected failure, no skips.

### The new screens (Task 21, deployed 2026-12-06 ~13:40 UTC)

The website now runs with `--site` (`deploy/start-web.sh`): `/` is the Midnight home screen, each
book opens its book screen, and `/classic` is the old terminal view. Everything is read from
Postgres; the home screen's "Scheduled robots" panel reads the worker's `job_runs` (shares,
currencies, daytrader only; the monthly jobs are on the Runs page). The screens came from
`feat/mac-dashboard` (PR #108, still open), merged locally; if that PR gets more fixes, merge them
in again before redeploying the website.

Checked on the live site: every route and method as before plus `/classic` 200; `/api/home` takes
0.06–0.16 s inside the container (about 0.7 s from Sydney is network: `/healthz` takes the same);
two share books opened together on a cold price cache both got prices (25 s and 38 s), no error;
the page draws in a real browser with no script errors (only a missing `favicon.ico`). The worker
was **not** redeployed: it keeps running the pre-merge code, which matches `main`.

The trial starts with the first scheduled job, the daytrader at **2026-12-07 00:07 UTC** (11:07
Monday, Sydney). GitHub Actions keeps running the real books throughout, so the trial books on
Railway are a parallel copy: what they do changes nothing on GitHub.

**Trial result (checked 2026-12-19): every check passed.** Details, cost and the rehearsed way back:
`docs/superpowers/specs/2026-11-14-railway-hosting-trial.md`.

To re-run the report:
`railway ssh --service worker -- python -m trading_algo.worker.history --since 2026-12-07`.

## The switch (done 2026-12-19, 13:20–13:35 UTC, a Saturday)

- PR #110 merged to `main` (`36e61bb`); it changed no `state/` file. The five book workflows are
  disabled. `pre-railway` tags `main` just before.
- The trial books were exported first (Matt's Mac: `~/Trading-Algo-backups/2026-12-19-railway-trial`),
  then `gitsync bootstrap --replace` loaded `main`'s 8 books. An export compared identical to `main`.
- Worker log: "leader acquired; mode=live; jobs=…,gitsync". The nightly push was run once by hand:
  commit `6cbafac`, and a fresh export compared identical to it. Audit of the live books: 0 errors,
  11 warnings, the same as on GitHub.
- `publish-site.yml` ran once by hand; the Pages site shows its data date and links to the live site.

**Deploys.** `web` and `worker` are connected to this repo's `main`. A merge that touches a watched
path (listed above) redeploys them; the worker finishes its current job first. Railway marks other
commits "SKIPPED", including the nightly one. To deploy anyway, for example after changing a
variable with `--skip-deploys`: `railway redeploy --service worker --from-source`.

## The nightly push to GitHub

At 23:45 UTC the worker commits the books to `main` (`chore(state): nightly export from Railway
[skip ci]`). It signs in with a **deploy key**: an SSH key that opens this one repository and nothing
else ([GitHub docs](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys)).
The public half is on the repo as "Railway worker nightly state push" (write access); the private half
exists only in the worker's `GITHUB_DEPLOY_KEY_SECRET`. It has no expiry date, but it was added with the
`gh` command line tool: signing that tool out of GitHub in your account settings deletes the key too.

- **To cancel it:** `gh repo deploy-key list`, then `gh repo deploy-key delete <id>`. Pushes stop at once.
- **To replace it:** make a new pair with `ssh-keygen -t ed25519`, add the public half with
  `gh repo deploy-key add --allow-write`, set the variable to the base64 of the private half, and
  delete both local files.
- GitHub's own identity is pinned in `gitsync.py` (`GITHUB_HOST_KEY`). If GitHub ever changes it, the
  push fails with "Host key verification failed": copy the new one from `https://api.github.com/meta`.

## Library versions

`deploy/constraints.txt` pins every library to the exact version the live worker runs. The image, CI
and the Pages build all install from it, so a deploy never picks up a new version by itself and the
tests run on what is live. `requirements.txt` still says what is needed.

- **To upgrade:** change the line in `deploy/constraints.txt`, let CI pass, merge (that redeploys).
  Dependabot is set to propose this weekly.
- **To match your own machine:** `pip install -r requirements.txt -c deploy/constraints.txt`.

## Opening cash (one-off, for the books opened 2026-11-13)

The audit compares each book's cash with its trade record. It needs the cash the book opened with;
new books store it, these four did not, so it used today's exchange rate and reported a moved rate as
missing cash. After the code that reads `opening_cash` is deployed, and when no job is running or due:

1. Back up: `railway ssh --service worker -- python -m trading_algo.state_io export --to /tmp/before-opening-cash`,
   and confirm last night's commit to `main` is there.
2. Check, writing nothing: `railway ssh --service worker -- python scripts/record_opening_cash.py`.
   It refuses a book whose trade record does not explain its cash.
3. Write: the same with `--apply`. **To reverse:** the same with `--undo`, which restores the books exactly.

Older code ignores the extra number, so rolling the code back does not need the undo.

## Safety rules (from the build's reviews)

- **Back up before replacing.** Run `state_io export` (or check Railway's latest backup) before
  any `import --replace` or `gitsync bootstrap --replace`. Replace wipes the books, docs and run
  history.
- **Bootstrap only when nothing is running or due.** A job finishing during an import would
  overwrite a freshly imported book.
- **Never set Postgres `log_statement` to `ddl` or `all`.** The read-only login's password would be
  written into the database log.
- **Ending every login session:** sessions are stateless, so changing `SESSION_SECRET` or
  `SITE_PASSWORD` is the only way to end them all.
- **Manual or admin work happens inside the worker** via `railway ssh --service worker -- …`, never
  from a laptop. The database has no public address on purpose.

## The way back to GitHub

Do this when no job is running or due (the worker's log prints the next one).

1. Export and commit, while the worker is still up: `railway ssh --service worker -- python -m
   trading_algo.worker.gitsync sync` (needs `WORKER_MODE=live` and the deploy key), or
   `state_io export` plus a manual commit.
2. Stop the worker (`railway down --service worker`, or set its replicas to 0).
3. Uncomment the `schedule:` blocks in the five book workflows, push, then `gh workflow enable` each.
4. Remove the `publish-site.yml` schedule.

The tag `pre-railway` marks `main` as it was just before the switch.
