# Railway runbook: Trading-Algo piece 1

Written for Matt and for whoever operates the Railway setup (usually Claude). It covers how the
project was set up, the trial, the switch from GitHub, and the way back. Design:
`docs/superpowers/specs/2026-11-14-railway-hosting-design.md`. Plan: Tasks 18–20 in
`docs/superpowers/plans/2026-11-14-railway-hosting-piece1.md`.

## Go decisions

| Date | Matt's words | What it covers |
|---|---|---|
| 2026-12-06 | "set it up" | Task 18: create the Railway project in trial mode (paid resources). |

The switch from GitHub (Task 20) needs its own go.

## What exists (created 2026-12-06)

- **Project** `trading-algo` (ID `0445be08-4079-4593-839f-82705177cc26`), environment `production`,
  in the workspace "mattfanning90-sudo's Projects".
- **Services**, created from `.railway/railway.ts` with `railway config apply`:
  - `postgres`: the database, with a 5 GB volume. **It has no public address**: its variables
    include no TCP-proxy entries, so nothing outside Railway's private network can reach it.
  - `worker`: start command `python -m trading_algo.worker`.
  - `web`: start command `sh deploy/start-web.sh`, health check `/healthz`.
- **Variables** (names only; values are never written down here):

  | Service | Variable | Set by | Value |
  |---|---|---|---|
  | worker | `DATABASE_URL` | project file | reference to the database, main user |
  | worker | `WORKER_MODE` | Claude | `trial` |
  | worker | `WEB_DB_PASSWORD` | Claude | generated, 32 random bytes |
  | web | `DATABASE_URL` | Claude | `postgresql://web_ro:${{worker.WEB_DB_PASSWORD}}@${{postgres.PGHOST}}:${{postgres.PGPORT}}/${{postgres.PGDATABASE}}` (the read-only login) |
  | web | `SESSION_SECRET` | Claude | generated, 32 random bytes |
  | web | `SITE_PASSWORD` | **Matt** | at least 16 characters; shorter keeps the Runs page switched off |
  | worker, web | `TIINGO_API_SECRET` | **Matt** | the same value as the GitHub secret (backup price source) |
  | worker | `ALERT_WEBHOOK_URL`, `GITHUB_TOKEN` | **Matt, at the switch only** | not set during the trial |

  The project file declares every one of these as `preserve()`, so a later `railway config apply`
  never wipes or overwrites them. Service names in `${{…}}` references are **lowercase**
  (`postgres`, `worker`), matching the project file.

## Matt's dashboard checklist (do before Claude loads any data)

1. **Region**: open each of `postgres`, `worker` and `web` → Settings → Region → US West. The
   database volume is empty now, so this is free; after the books are loaded it means moving data.
2. **Backups**: `postgres` → Backups → tick Daily, Weekly and Monthly.
3. **Site password**: `web` → Variables → add `SITE_PASSWORD` (16+ characters, not used anywhere else).
4. **Tiingo key**: add `TIINGO_API_SECRET` to `worker` and to `web`.
5. **Restart policy** (the project file can't express it): `web` → Settings → Deploy → Restart
   policy "On failure"; `worker` → "Always".
6. **Draining time** for `worker` (how long Railway lets a stopping worker finish its job before
   force-stopping it): Settings → Deploy → set it to 1800 seconds (the longest a job step may run).

Watch paths only matter once the services are connected to GitHub (at the switch, Task 20). Then
set them for `web` and `worker` to `trading_algo/**`, `deploy/**`, `.railway/**`, `Dockerfile`,
`requirements.txt`, and **never** `state/`. That last part stops the nightly backup commit from
restarting the worker.

## Trial (Task 18 steps 5–6, then Task 19)

Run from `~/Trading-Algo-railway` (linked to the project):

```bash
railway up --service worker --detach      # build + deploy the worker from this folder (nothing pushed to GitHub)
railway logs --service worker              # expect: migrate, "leader acquired; mode=trial; jobs=…", "next: … UTC"
railway ssh --service worker -- cat /proc/1/comm                      # expect: tini
railway ssh --service worker -- python -c "import os,psycopg;c=psycopg.connect(os.environ['DATABASE_URL']);print(c.execute('select rolsuper from pg_roles where rolname=current_user').fetchone())"   # expect: (True,)
railway ssh --service worker -- python -m trading_algo.worker.gitsync bootstrap --replace   # seed the trial books from GitHub main
railway up --service web --detach
railway domain --service web               # the public address
```

Checks:
- `curl -fsS https://<domain>/healthz` prints `ok`.
- `/api/overview` returns 200, and a POST to it returns 405.
- `/api/runs` returns 401 until you sign in.

Each morning (Sydney time) during the trial:
`railway ssh --service worker -- python -m trading_algo.worker.history --since <trial start date>`.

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

1. Stop the worker (`railway down --service worker`, or set its replicas to 0).
2. Export and commit: `railway ssh --service worker -- python -m trading_algo.worker.gitsync sync`
   (it needs `WORKER_MODE=live` and `GITHUB_TOKEN`), or `state_io export` plus a manual commit.
3. `gh workflow enable` the five book workflows and restore their `schedule:` blocks.
4. Remove the `publish-site.yml` schedule.
