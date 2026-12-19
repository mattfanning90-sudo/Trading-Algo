# Railway Hosting — Piece 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run every paper book on Railway, on time, with Postgres as the one store and a public, read-only website. Keep GitHub for tests, research jobs and the Pages site.

**Architecture:** One image, three Railway services: `web` (the existing stdlib dashboard server, public and read-only, with prices shared through a 15-minute cache), `worker` (one long-running scheduler that runs today's workflow commands as subprocesses at today's UTC times), and Railway Postgres. A single backend switch in `storage.py` (`DATABASE_URL` set → Postgres, else today's SQLite + files) means the engines, the readers and the offline test suite keep one code path. A nightly export commits the books back to `main` in today's exact format, which serves as the off-site backup, the public site's data and the way back.

**Tech Stack:** Python 3.11, pandas/numpy (existing), `psycopg[binary]>=3.2` (the only new dependency), Postgres 16, Docker, Railway, GitHub Actions (CI + public site only).

**Spec:** `docs/superpowers/specs/2026-11-14-railway-hosting-design.md` (approved by Matt 2026-11-14). Executors read both.

## Global Constraints

- Python `>=3.11` (`pyproject.toml`). The image is `python:3.11-slim`, the same version the workflows use.
- Postgres only when `DATABASE_URL` is set. Otherwise SQLite + files, byte-for-byte unchanged. `pytest -q` passes offline with no Postgres and no `psycopg` installed (import `psycopg` lazily, only inside `pg_store`).
- Schedules are UTC and copied exactly from the workflows: equity `30 21 * * 1-5` · FX `0 23 * * 1-5` · day trader `7 0-22 * * 1-5` · swarm `0 2 1 * *` · monthly report `0 3 1 * *`.
- Catch-up window: 6 hours for daily and monthly jobs. None for the hourly day trader.
- Website: visitor pages are public with no login; Matt's one login (`SITE_PASSWORD` + `SESSION_SECRET`, cookie `HttpOnly; Secure; SameSite=Lax`) unlocks only the Runs page (Matt, 2026-11-14). It listens on `0.0.0.0:$PORT`. It binds a public address only with `--public`. It answers GET and HEAD only, plus `POST /login` (405 otherwise). Market data is fetched at most once per 15 minutes per region, whatever the number of visitors. No response contains a secret. Its database login can only read.
- Postgres has no public address. Railway's default TCP proxy on the Postgres service is removed.
- Git-owned documents: `backtest_equity.json` and `permtest_*.json`. The worker imports them from `main` and never writes them back.
- The nightly export commit to `main` carries `[skip ci]`. It contains the book JSON files **and** `state/paper_books.db` and `state/fx_books.db`.
- Trial: at least 3 weekdays. Every job starts within 10 minutes of its slot, and the day trader gets 23 runs per weekday.
- CLAUDE.md invariants 1–6 hold. No strategy, schedule, universe or cost change.
- Every stored-data change ships with forward and backward conversion, a backup taken first, and a tested restore.
- Anything Matt or a visitor reads (the site banner, error pages, alerts) is in plain English.
- No secret in the repo. The `detect-secrets` CI gate stays.
- Each of these needs Matt's explicit go at the time: pushing to GitHub, creating or changing Railway resources, disabling GitHub workflows, and the switch-over.
- **Docs first (Matt, 2026-11-14: "reference code libraries where needed, like context 7 or other best in class").** Before writing code or config that depends on a library's or platform's behaviour, read its current official docs. Use Context7 when it is authorised in the session; otherwise read the official site directly. Put the URL in the commit body wherever a non-obvious choice rests on it. Don't rely on memory for an API's details. The sources for this plan:
  - psycopg 3: <https://www.psycopg.org/psycopg3/docs/>, especially "Adapting basic types" (JSON) and "Connection classes".
  - PostgreSQL 16: <https://www.postgresql.org/docs/16/>, especially §8.14 JSON types (`json` keeps key order, `jsonb` doesn't, verified 2026-11-14), advisory locks and `GRANT`.
  - Railway: <https://docs.railway.com/>, especially Infrastructure as Code, cron jobs, volumes, backups, private networking and variables. Config as Code is deprecated, with a cutoff on 2026-12-01.
  - GitHub Actions: service containers, `actions/deploy-pages`.
  - Docker: the official `python` image.
  - Python standard library: `http.server`, `hmac`, `secrets`, `zoneinfo`, `subprocess`.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Changes from the design (for Matt, with reasons)

1. **Books are stored as Postgres `json`, not `jsonb`.** `jsonb` re-sorts dictionary keys, and the engines may rely on the order keys were written in. `json` keeps the text byte-for-byte, so behaviour stays identical (G4). The data can still be queried, and converted to `jsonb` later if research needs it.
2. **Run manifests and the experiment ledger stay as files.** Only research backtests write them (`run_backtest.py`, `backtest_store.py`), and nothing on Railway reads or writes them, so moving them would be work with no use.
3. **The image installs `requirements.txt` as it is, test tools included.** Splitting it would also change CI (`ci.yml:54`) and the web-session setup hook. The cost is roughly 60 MB of image.
4. **The worker runs one job at a time.** That's stricter than "never two copies of the same job", and it keeps memory predictable on a small box.
5. **A job cut off by a restart is not re-run automatically.** It's marked "interrupted", an alert goes out, and it's re-run by hand. Blindly re-running a half-finished equity run could act twice on the same day.
6. **The worker starts in trial mode by default.** It writes nothing to git unless `WORKER_MODE=live` is set at the switch.
7. **The website's late and missed thresholds become 15 minutes and 2 hours.** The 8½-hour and 14-hour thresholds were measured on GitHub's lateness and would hide a real fault on Railway.
8. **The trial deploys by uploading from the laptop (`railway up`).** Nothing gets pushed to GitHub before the switch.
9. **Railway's project file replaces `railway.json`.** Railway deprecated per-service config files, with a cutoff on 2026-12-01, so the services, database and start commands go in one project file, `.railway/railway.ts` (found by checking the docs, 2026-11-14).
10. **Matt's login unlocks a Runs page** (2026-11-14): every scheduled run, with its timing, result, audit and log. Visitor pages stay open.

## Review Focus

The five situations most likely to bite that no feature test naturally covers. Each has a pinned test in the task named.

1. **The worker restarts mid-job** (for example a deploy at 21:31). Expected: the stuck "running" record is marked interrupted and an alert is sent; the job is not silently re-run. Pinned in Task 10, `test_startup_marks_running_rows_abandoned_and_alerts`.
2. **The database is unreachable when a job is due.** Expected: the job doesn't run (it can't save anyway), an alert says why, and the worker carries on to the next slot. Pinned in Task 9, `test_db_unreachable_skips_and_alerts`, and Task 10, `test_loop_survives_a_crashing_job`.
3. **Someone pushes to `main` between the nightly fetch and push.** Expected: the worker rebases and retries up to 3 times and never force-pushes; if it still fails, an alert goes out and the data stays safe in Postgres. Pinned in Task 11, `test_push_race_rebases_never_forces`.
4. **Many visitors at once, or a tab left open for days** (the classic view refreshes every 5 seconds). Expected: at most one market-data download per region every 15 minutes; everyone else gets the saved copy. Two simultaneous first visits trigger one download, not two. Pinned in Task 13, `test_many_visitors_share_one_download` and `test_simultaneous_first_visits_download_once`.
5. **A stale `state/*.json` sits on disk in Postgres mode** (for example the website run from a checkout against the Railway database). Expected: ignored; the site shows only Postgres. Pinned in Task 5, `test_registry_ignores_stale_json_in_postgres_mode`.

---

## File structure

**Create**
| File | Responsibility |
|---|---|
| `trading_algo/pg_store.py` | The only module that imports `psycopg`. Connection, schema (`migrate`), book/doc/job-run/ui-state queries, advisory locks. |
| `trading_algo/books.py` | One way for readers to list and read books: files in file mode, Postgres in Postgres mode. |
| `trading_algo/state_io.py` | `import` / `export` / `compare` between a `state/` directory and Postgres (the forward/backward conversion). |
| `trading_algo/worker/__init__.py` | Package marker. |
| `trading_algo/worker/schedule.py` | Cron matcher, `SCHEDULE`, catch-up windows. |
| `trading_algo/worker/jobs.py` | The five jobs as ordered command lists mirrored from the workflows, plus `gitsync`. |
| `trading_algo/worker/runner.py` | Runs one job: claims the slot, runs subprocesses, audits, records, alerts. |
| `trading_algo/worker/history.py` | Reads `job_runs`: punctuality report, day-trader counts, job health for the home screen. |
| `trading_algo/worker/gitsync.py` | Nightly export to `main` and the bootstrap import from `main`. |
| `trading_algo/worker/__main__.py` | The long-running loop: leader lock, catch-up, one job at a time; `run <job>` for manual runs. |
| `trading_algo/dashboard/auth.py`, `static/login.html`, `static/runs.html` | Matt's sign-in and the Runs page (Task 15). |
| `trading_algo/dashboard/price_cache.py` | A shared 15-minute cache for market data, so visitors never trigger their own downloads. |
| `scripts/pg_test_env.sh` | Starts a throwaway local Postgres and prints the `TEST_DATABASE_URL` export line. |
| `Dockerfile`, `.dockerignore` | The one image. |
| `deploy/start-web.sh`, `.railway/railway.ts` | The web start script, and Railway's project file (services, database, start commands, health check, variables). |
| `deploy/README.md` | Runbook: provision, trial, switch, way back. |
| `.github/workflows/publish-site.yml` | Rebuilds the public Pages site daily from `main`. |
| `tests/fixtures/workflows_2026-11-14/` | Frozen copies of the five workflow files, the source of truth for the schedule and command tests. |

**Modify:** `storage.py`, `paper_trade.py`, `forex/fx_book.py`, `forex/champions.py`, `forex/evolve.py`, `forex/permtest.py`, `forex/run_backtest.py`, `forex/swarm_view.py`, `dashboard/backtest_store.py`, `dashboard/registry.py`, `dashboard/overview.py`, `verify.py`, `state_repair.py`, `dashboard/server.py`, `dashboard/__main__.py`, `dashboard/export.py`, `tests/conftest.py`, `requirements.txt`, `.github/workflows/ci.yml`; at the switch, the five book workflows, `CLAUDE.md`, `docs/README.md` and `obsidian/Infrastructure/Railway Deployment.md`.

**Line numbers below were read on 2026-11-14 at `f386c88`. Grep for the code before editing.**

---

## Phase 1 — Postgres as the one store

### Task 1: `pg_store` and the Postgres test harness

**Files:**
- Create: `trading_algo/pg_store.py`, `scripts/pg_test_env.sh`, `tests/test_pg_store.py`
- Modify: `tests/conftest.py` (add fixtures), `requirements.txt` (add `psycopg[binary]>=3.2` under the runtime block), `.github/workflows/ci.yml` (test job gets a Postgres service)

**Interfaces:**
- Produces:
  - `connect(url: str | None = None) -> psycopg.Connection`: opens a new connection, autocommit on; `url` defaults to `os.environ["DATABASE_URL"]`.
  - `shared() -> psycopg.Connection`: a per-process autocommit connection, recreated if closed or broken.
  - `reset_shared() -> None`: closes it; tests call this between backends.
  - `migrate(conn) -> None`: idempotent DDL (below). Never called by the web service.
  - `book_load(conn, store: str, account: str) -> dict | None`
  - `book_save(conn, store: str, account: str, payload: str) -> None`: `payload` is JSON text already serialised by the caller.
  - `book_accounts(conn, store: str) -> list[str]`: sorted.
  - `book_has(conn, store: str, account: str) -> bool`
  - `doc_get(conn, key: str) -> dict | None`
  - `doc_put(conn, key: str, payload: str, owner: str) -> None`: `owner` must be `"worker"` or `"git"`.
  - `doc_keys(conn, prefix: str = "") -> list[str]`
  - `advisory_lock(name: str)` (context manager): opens its own connection, `pg_advisory_lock(hashtext(name))`, releases and closes on exit (even on exceptions).
  - `try_leader(conn) -> bool`: `pg_try_advisory_lock(hashtext('worker:leader'))`, session-level.
- DDL (exact):
  ```sql
  CREATE TABLE IF NOT EXISTS books (store text NOT NULL, account text NOT NULL, state json NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (store, account));
  CREATE TABLE IF NOT EXISTS docs (key text PRIMARY KEY, owner text NOT NULL CHECK (owner IN ('worker','git')),
    body json NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
  CREATE TABLE IF NOT EXISTS job_runs (id bigserial PRIMARY KEY, job text NOT NULL, slot timestamptz NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running','ok','failed','abandoned')),
    verdict text CHECK (verdict IN ('pass','error','unknown')), log text NOT NULL DEFAULT '', manual boolean NOT NULL DEFAULT false,
    UNIQUE (job, slot));
  ```
- Test fixtures added to `tests/conftest.py`:
  - `pg_url`: skips when `TEST_DATABASE_URL` is unset. Otherwise creates schema `t_<uuid8>` and yields `TEST_DATABASE_URL` with `options=-csearch_path%3Dt_<uuid8>` appended. Drops the schema afterwards.
  - `pg_backend(monkeypatch, pg_url, tmp_path)`: sets `DATABASE_URL=pg_url`, calls `pg_store.reset_shared()` and `migrate(shared())`, and yields `tmp_path`. Resets again on teardown.

- [ ] **Step 1: Write the failing tests** in `tests/test_pg_store.py`

```python
def test_book_text_round_trips_byte_for_byte(pg_backend):
    conn = pg_store.shared()
    payload = json.dumps({"z": 1, "a": {"y": 2, "b": 3}}, indent=2)
    pg_store.book_save(conn, "paper_books.db", "full", payload)
    got = pg_store.book_load(conn, "paper_books.db", "full")
    assert list(got) == ["z", "a"] and list(got["a"]) == ["y", "b"]

def test_stores_are_separate_namespaces(pg_backend):
    conn = pg_store.shared()
    pg_store.book_save(conn, "paper_books.db", "full", "{}")
    assert pg_store.book_accounts(conn, "fx_books.db") == []
    assert pg_store.book_has(conn, "paper_books.db", "full")

def test_doc_owner_is_checked(pg_backend):
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_store.doc_put(pg_store.shared(), "x.json", "{}", owner="laptop")

def test_job_slot_can_only_be_claimed_once(pg_backend):
    conn = pg_store.shared()
    conn.execute("INSERT INTO job_runs (job, slot) VALUES ('fx', '2026-11-16T23:00Z')")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO job_runs (job, slot) VALUES ('fx', '2026-11-16T23:00Z')")

def test_migrate_is_idempotent(pg_backend):
    pg_store.migrate(pg_store.shared())  # second call must not raise

def test_advisory_lock_blocks_a_second_holder(pg_backend):
    # thread A takes advisory_lock("book:full"), sets an event and sleeps 0.5 s;
    # thread B then calls advisory_lock("book:full") and records when it got it.
    # B's acquisition time must be at or after A's release time.
    ...

def test_only_one_leader(pg_backend):
    a, b = pg_store.connect(), pg_store.connect()
    assert pg_store.try_leader(a) is True
    assert pg_store.try_leader(b) is False
    a.close()
    assert pg_store.try_leader(b) is True
```

- [ ] **Step 2: Start local Postgres and confirm the tests fail.** `scripts/pg_test_env.sh` runs `initdb` into `${TMPDIR}/trading-algo-pg` if it's missing, starts it on port 54329 with `pg_ctl`, and prints `export TEST_DATABASE_URL=postgresql://postgres@localhost:54329/postgres`. Then run: `pip install "psycopg[binary]>=3.2" && eval "$(bash scripts/pg_test_env.sh)" && pytest tests/test_pg_store.py -v`. Expected: FAIL with `ModuleNotFoundError: trading_algo.pg_store`.
- [ ] **Step 3: Implement `pg_store.py`** with the interfaces above. Save with `INSERT ... ON CONFLICT (store, account) DO UPDATE SET state = excluded.state, updated_at = now()`, passing the payload as text cast `%s::json`. Psycopg's default loader parses `json` columns into dicts that keep their key order.
- [ ] **Step 4: Run the tests.** `pytest tests/test_pg_store.py -v` → all PASS. Then `env -u TEST_DATABASE_URL pytest -q tests/test_pg_store.py` → all SKIPPED (no Postgres is fine).
- [ ] **Step 5: Add Postgres to CI.** In `ci.yml`'s test job, add a `services.postgres` entry: image `postgres:16`, env `POSTGRES_PASSWORD: postgres`, port `5432:5432`, health check `pg_isready`. Add job env `TEST_DATABASE_URL: postgresql://postgres:postgres@localhost:5432/postgres`. <!-- pragma: allowlist secret -->
- [ ] **Step 6: Run the full suite.** `pytest -q` → passes with no new failures. Note the baseline pass count in the commit message.
- [ ] **Step 7: Commit.** `git add trading_algo/pg_store.py scripts/pg_test_env.sh tests/test_pg_store.py tests/conftest.py requirements.txt .github/workflows/ci.yml && git commit -m "feat(storage): Postgres store module and test harness"`

### Task 2: The backend switch in `storage.py`

**Files:**
- Modify: `trading_algo/storage.py`
- Test: `tests/test_storage_backends.py`

**Interfaces:**
- Consumes: Task 1's `pg_store.*`.
- Produces (`storage`):
  - `using_postgres() -> bool`: true when `DATABASE_URL` is set and non-empty.
  - `db_load`, `db_save`, `db_accounts`, `db_has`: **signatures unchanged**. On Postgres, `store = os.path.basename(db_path)` (`"paper_books.db"` / `"fx_books.db"`). `db_save` serialises with `json.dumps(state, indent=2, allow_nan=False)`, the same as today.
  - `sqlite_load(db_path, account) -> dict | None`, `sqlite_save(db_path, account, state) -> None` and `sqlite_accounts(db_path) -> list[str]`: today's SQLite bodies under public names. `state_io` uses them to read and write `.db` files while `DATABASE_URL` is set.
  - `account_lock(name, lock_dir=None)`: on Postgres, `pg_store.advisory_lock("book:" + name)`. Otherwise unchanged.
  - `GIT_OWNED_PREFIXES = ("backtest_equity.json", "permtest_")`
  - `doc_owner(key: str) -> str`: `"git"` if the key starts with a git-owned prefix, else `"worker"`.
  - `class GitOwnedDocError(RuntimeError)`
  - `read_doc(path: str) -> dict | None`. Files: parse JSON; `None` if missing or unreadable. Postgres: `doc_get(basename(path))`.
  - `write_doc(path: str, obj: dict, *, allow_git_owned: bool = False) -> None`. Files: `atomic_write_json`. Postgres: refuses git-owned keys with `GitOwnedDocError` (message names the file and says "owned by git: produce it off Railway and commit it") unless `allow_git_owned` is set.
  - `write_mirror(path: str, state: dict) -> None`. Files: `atomic_write_json`. Postgres: does nothing.
  - `read_mirror(path: str) -> dict | None`. Files: parse JSON or `None`. Postgres: always `None`.
  - `mirror_names(directory: str, prefix: str) -> list[str]`. Files: sorted account names from `prefix*.json`. Postgres: `[]`.

- [ ] **Step 1: Write the failing tests.** Add a `backend` fixture parametrised `["sqlite", "postgres"]`; the Postgres case uses `pg_backend` and skips without it. Each test uses `d = tmp state dir`.

```python
def test_book_round_trip_keeps_key_order(backend):
    s = {"z": 1, "a": {"y": 2, "b": 3}, "equity_history": [["2026-11-13", 100.0]]}
    storage.db_save(os.path.join(backend, "paper_books.db"), "full", s)
    got = storage.db_load(os.path.join(backend, "paper_books.db"), "full")
    assert got == s and list(got) == ["z", "a", "equity_history"]

def test_accounts_are_per_store(backend):
    storage.db_save(os.path.join(backend, "paper_books.db"), "full", {})
    assert storage.db_accounts(os.path.join(backend, "fx_books.db")) == []
    assert storage.db_has(os.path.join(backend, "paper_books.db"), "full")

def test_doc_round_trip_and_missing_is_none(backend):
    p = os.path.join(backend, "champions_matt.json")
    assert storage.read_doc(p) is None
    storage.write_doc(p, {"roster": []})
    assert storage.read_doc(p) == {"roster": []}

def test_postgres_refuses_worker_write_to_git_owned_doc(pg_backend):
    with pytest.raises(storage.GitOwnedDocError, match="owned by git"):
        storage.write_doc(os.path.join(pg_backend, "permtest_matt.json"), {"p": 0.5})
    storage.write_doc(os.path.join(pg_backend, "permtest_matt.json"), {"p": 0.5}, allow_git_owned=True)

def test_mirror_is_noop_on_postgres(pg_backend):
    p = os.path.join(pg_backend, "paper_state_full.json")
    with open(p, "w") as f: f.write('{"stale": true}')
    storage.write_mirror(os.path.join(pg_backend, "paper_state_new.json"), {"x": 1})
    assert not os.path.exists(os.path.join(pg_backend, "paper_state_new.json"))
    assert storage.read_mirror(p) is None
    assert storage.mirror_names(pg_backend, "paper_state_") == []

def test_mirror_writes_files_on_sqlite(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    storage.write_mirror(str(tmp_path / "paper_state_full.json"), {"x": 1})
    assert storage.mirror_names(str(tmp_path), "paper_state_") == ["full"]

def test_account_lock_is_exclusive_on_postgres(pg_backend):
    # same two-thread ordering check as Task 1, but through storage.account_lock("full")
    ...
```

- [ ] **Step 2: Run them.** `pytest tests/test_storage_backends.py -v` → FAIL (`using_postgres` / `read_doc` undefined).
- [ ] **Step 3: Implement the switch** in `storage.py`. `pg_store` is imported inside the Postgres branches only, so file mode never imports `psycopg`. Update the module docstring: Postgres is the source of truth when `DATABASE_URL` is set, and the JSON mirror is file mode only.
- [ ] **Step 4: Run the tests.** `pytest tests/test_storage_backends.py -v` → PASS. Then `pytest -q` → same pass count as Task 1.
- [ ] **Step 5: Commit.** `git commit -m "feat(storage): one backend switch — Postgres when DATABASE_URL is set"`

### Task 3: The engines save and load books through the switch

**Files:**
- Modify: `trading_algo/paper_trade.py` (around 64–111), `trading_algo/forex/fx_book.py` (around 86–112 and 175–181), `trading_algo/state_repair.py` (around 131)
- Test: `tests/test_engines_on_postgres.py`

**Interfaces:**
- Consumes: Task 2 (`write_mirror`, `read_mirror`, `mirror_names`).
- Produces: no new names. `account_exists`, `load_state`, `save_state` and `fx_book.list_accounts` keep their signatures.
- Edits:
  - `save_state`: `storage.atomic_write_json(_state_file(a), state)` becomes `storage.write_mirror(_state_file(a), state)`.
  - `load_state` fallback: the open/`json.load` becomes `storage.read_mirror(path)`, and the existing "No account" error is kept when it returns `None`.
  - `account_exists`: `os.path.exists(...)` becomes `storage.read_mirror(...) is not None`. In file mode a corrupt file used to count as existing; keep that by checking `os.path.exists` **only** when `not storage.using_postgres()`.
  - `fx_book.list_accounts`: the `os.listdir` loop becomes `storage.mirror_names(STATE_DIR, "fx_state_")`.
  - `state_repair`: `atomic_write_json(json_path, ...)` becomes `storage.write_mirror(json_path, ...)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_postgres_cycle_touches_no_state_files(pg_backend, tmp_path, monkeypatch, paper_cycle):
    ro = tmp_path / "state"; ro.mkdir(); ro.chmod(0o555)          # read-only, empty
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(ro))
    monkeypatch.setattr(fx_book, "STATE_DIR", str(ro)); monkeypatch.setenv("FX_STATE_DIR", str(ro))
    paper_trade.init_account("full", 100000.0)   # use the real init entry point (grep `--init` handling in paper_trade.main)
    paper_cycle("full", sessions=2)               # existing fixture, tests/conftest.py:38
    fx_book.init_account("matt", 10000.0, "default")   # signature at fx_book.py:289
    fx_book.run_once("matt", synthetic=True)
    assert list(ro.iterdir()) == []
    assert storage.db_accounts(paper_trade._db_path()) == ["full"] and "matt" in fx_book.list_accounts()

def test_postgres_load_ignores_a_stale_json_book(pg_backend, monkeypatch):
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(pg_backend))
    storage.db_save(paper_trade._db_path(), "full", VALID_BOOK)  # a minimal valid book, built via init on sqlite then loaded
    (pg_backend / "paper_state_full.json").write_text(json.dumps({**VALID_BOOK, "cash": -1}))
    assert paper_trade.load_state("full")["cash"] == VALID_BOOK["cash"]

def test_missing_account_still_says_run_init(pg_backend, monkeypatch):
    monkeypatch.setattr(paper_trade, "STATE_DIR", str(pg_backend))
    with pytest.raises(SystemExit, match="--init"):
        paper_trade.load_state("nobody")
```

- [ ] **Step 2: Run them.** `pytest tests/test_engines_on_postgres.py -v` → FAIL: the read-only directory gets written to, or raises `PermissionError`.
- [ ] **Step 3: Make the edits** listed in Interfaces. If the cycle still writes anything under the state directory (the lock dir, a cache), route that write through the switch too. A write under `state/` in Postgres mode is an AC4 failure, not something to work around in the test.
- [ ] **Step 4: Run the tests.** `pytest tests/test_engines_on_postgres.py -v` → PASS. `pytest -q` → no regressions (file mode unchanged). `python -m trading_algo.ci_regression --check` → green.
- [ ] **Step 5: Commit.** `git commit -m "feat(storage): engines save books through the backend switch"`

### Task 4: Documents go through the switch

**Files:**
- Modify: `forex/champions.py` (`save_roster`/`load_roster`, around 44–55), `forex/evolve.py` (`write_log`/`read_log`, around 219–228), `forex/permtest.py` (`write_report`/`load_report`, around 81–96), `forex/run_backtest.py` (cache write, around 201–206), `forex/swarm_view.py` (`_read_json`, around 30), `dashboard/backtest_store.py` (`load_backtest` around 36–49, writer around 161–163)
- Test: `tests/test_docs_on_backends.py`

**Interfaces:**
- Consumes: `storage.read_doc` / `storage.write_doc` (Task 2).
- Produces: no new public names. Every state-document read becomes `storage.read_doc(path)` and every write becomes `storage.write_doc(path, obj)`. The path helpers (`champions_path`, `swarm_log_path`, `report_path`, `_cache_path`) are unchanged.
- File mode keeps each writer's current JSON formatting. `write_doc` takes the payload; where a writer used `json.dump(..., sort_keys=True)` (permtest) or no indent (run_backtest, backtest_store), add a keyword pass-through `write_doc(path, obj, *, allow_git_owned=False, **dumps)` so file bytes don't change.
- `run_backtest --out <path>` stays a plain file write; only the default state path goes through `write_doc`.
- `permtest.write_report` and the `backtest_store` writer run off Railway. In Postgres mode they raise `GitOwnedDocError` by design.

- [ ] **Step 1: Write the failing tests** (parametrised over `backend` where marked)

```python
def test_champion_roster_round_trip(backend, monkeypatch): ...      # save_roster → load_roster equal
def test_swarm_log_round_trip(backend, monkeypatch): ...            # write_log → read_log equal
def test_fx_backtest_cache_is_read_by_dashboard(backend, monkeypatch):
    # run_backtest's cache writer stores {"total_return": 0.1}; backtest_store.load_backtest("fx", "matt")
    # returns it with available=True
def test_permtest_report_import_then_champions_reads_it(pg_backend, monkeypatch):
    storage.write_doc(permtest.report_path("matt"), {"p_value": 0.2}, allow_git_owned=True)
    assert permtest.load_report("matt") == {"p_value": 0.2}
def test_permtest_write_refused_on_postgres(pg_backend, monkeypatch):
    with pytest.raises(storage.GitOwnedDocError): permtest.write_report("matt", {"p_value": 0.2})
def test_file_mode_bytes_unchanged_for_permtest(tmp_path, monkeypatch):
    # write_report output equals json.dumps(result, indent=2, sort_keys=True) exactly
```

- [ ] **Step 2: Run them.** `pytest tests/test_docs_on_backends.py -v` → FAIL on the Postgres cases.
- [ ] **Step 3: Make the edits** listed in Files.
- [ ] **Step 4: Run the tests.** `pytest tests/test_docs_on_backends.py -v` → PASS. Then `pytest -q`, which includes `test_fx_champions.py`, `test_fx_evolve.py`, `test_backtest_store_export.py` and `test_dashboard_swarm.py` → no regressions.
- [ ] **Step 5: Commit.** `git commit -m "feat(storage): swarm, champion, backtest and permtest documents through the switch"`

### Task 5: One seam for readers (`books.py`)

**Files:**
- Create: `trading_algo/books.py`
- Modify: `dashboard/registry.py` (`_peek` around 40–60 and `discover_accounts` around 142–163), `dashboard/overview.py` (`_load` around 33–36), `verify.py` (`discover` around 88–103)
- Test: `tests/test_books_seam.py`

**Interfaces:**
- Consumes: `storage.*` (Task 2), `paper_trade._db_path/_state_file`, `fx_book._db_path/_state_file`.
- Produces (`books`):
  - `KINDS = ("equity", "fx")`
  - `names(kind: str) -> list[str]`. File mode: exactly today's glob of `paper_state_*.json` / `fx_state_*.json`. Postgres: `storage.db_accounts(<db path for kind>)`.
  - `read(kind: str, account: str) -> dict`: raw book, no migration or validation. Raises `OSError`/`ValueError` when unreadable (file mode) or `KeyError` when missing (Postgres).
  - `peek(kind: str, account: str) -> dict | None`. File mode: today's `registry._peek` behaviour, moved here as-is (mtime cache, last good copy on a torn read). Postgres: `storage.db_load`, with `None` when missing.
- Edits:
  - `registry.discover_accounts` uses `books.names`/`books.peek`.
  - `overview._load` returns `books.peek(entry["kind"], entry["account"])`.
  - `verify.discover` loops `books.KINDS`/`books.names` and calls `books.read`, catching `(OSError, ValueError, KeyError)` into `{"_unreadable": repr(exc)}` as today.
  - `registry._peek` is deleted. Grep for any other caller and move it to `books.peek`.

- [ ] **Step 1: Write the failing tests**

```python
def test_registry_ignores_stale_json_in_postgres_mode(pg_backend, monkeypatch):   # Review Focus 5
    point both STATE_DIRs at pg_backend; db_save two equity books ("full", "small") and one FX ("matt")
    write a stale paper_state_old.json and fx_state_ghost.json into pg_backend
    accounts = [e["account"] for e in registry.discover_accounts()]
    assert set(accounts) == {"full", "small", "matt"}

def test_verify_discover_reads_postgres(pg_backend, monkeypatch):
    ... assert {(k, a) for k, a, _ in verify.discover()} == {("equity", "full"), ("fx", "matt")}

def test_overview_loads_from_postgres(pg_backend, monkeypatch):
    ... assert overview._load({"kind": "equity", "account": "full"}) == stored_book

def test_file_mode_names_match_todays_glob(tmp_path, monkeypatch):
    ... json files a, b plus a paper_books.db row "c" with no JSON → names("equity") == ["a", "b"]
```

- [ ] **Step 2: Run them.** `pytest tests/test_books_seam.py -v` → FAIL (`trading_algo.books` missing).
- [ ] **Step 3: Implement `books.py`** and make the three edits.
- [ ] **Step 4: Run the tests.** `pytest tests/test_books_seam.py -v` → PASS. Then `pytest -q`, which covers the dashboard, verify and overview tests → no regressions.
- [ ] **Step 5: Commit.** `git commit -m "feat(books): one reader seam — the dashboard and the audit see Postgres, never stale files"`

### Task 6: Forward and backward conversion (`state_io`)

**Files:**
- Create: `trading_algo/state_io.py`
- Test: `tests/test_state_io.py`

**Interfaces:**
- Consumes: `storage.*`, `pg_store.*`.
- Produces:
  - `BOOK_STORES = {"paper_books.db": "paper_state_", "fx_books.db": "fx_state_"}`
  - `import_dir(src: str, *, replace: bool = False, git_owned_only: bool = False) -> dict[str, int]`. Requires `using_postgres()`, else `SystemExit`.
    - Each book is taken from the SQLite row if one exists, else the JSON. That's the engines' own order (`paper_trade.py:77`).
    - Every other top-level `*.json` except `job_runs.json` is imported as a doc with `owner=doc_owner(key)`.
    - `replace` truncates `books`, `docs` and `job_runs` first.
    - `git_owned_only` imports only git-owned docs.
    - Returns `{"books": n, "docs": m}`.
  - `export_dir(dst: str) -> dict[str, int]`. Writes each book as its JSON mirror (`atomic_write_json`, `indent=2`) **and** into `dst/<store>` with `storage.sqlite_save`. Also writes every worker-owned doc, and `job_runs.json` (a list of rows with ISO timestamps). Never writes git-owned docs.
  - `compare(a: str, b: str) -> list[str]`: the differences between two `state/` directories, using the same book order (SQLite first) plus worker-owned docs. Empty means equal.
  - `main(argv) -> int`: `python -m trading_algo.state_io import --from DIR [--replace] [--git-owned-only]`, `export --to DIR`, `compare A B`. `compare` exits 1 if there are differences and prints each one.

- [ ] **Step 1: Write the failing tests**

```python
def test_round_trip_of_the_real_state_dir(pg_backend, tmp_path):            # AC3
    src = tmp_path / "src"; shutil.copytree(REPO / "state", src, ignore=shutil.ignore_patterns("archive", "manifests", "*.lock", "*.jsonl"))
    state_io.import_dir(str(src))
    dst = tmp_path / "dst"; dst.mkdir(); state_io.export_dir(str(dst))
    assert state_io.compare(str(src), str(dst)) == []
    for store, prefix in state_io.BOOK_STORES.items():
        for acct in storage.sqlite_accounts(str(src / store)):
            assert storage.sqlite_load(str(dst / store), acct) == json.load(open(dst / f"{prefix}{acct}.json"))

def test_export_never_writes_git_owned_docs(pg_backend, tmp_path): ...       # permtest_matt.json imported, absent from export
def test_replace_clears_books_docs_and_runs(pg_backend, tmp_path): ...
def test_git_owned_only_leaves_books_alone(pg_backend, tmp_path): ...
def test_import_refuses_without_postgres(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit): state_io.import_dir(str(tmp_path))
def test_compare_reports_a_changed_book(tmp_path): ...                       # differing cash → one line naming the account
```

- [ ] **Step 2: Run them.** `pytest tests/test_state_io.py -v` → FAIL.
- [ ] **Step 3: Implement `state_io.py`.**
- [ ] **Step 4: Run the tests.** `pytest tests/test_state_io.py -v` → PASS. If the real-state round trip shows a book whose SQLite row and JSON mirror already disagree on `main`, stop and report it to Matt: that is a live finding, not a test to loosen.
- [ ] **Step 5: Commit.** `git commit -m "feat(state_io): import, export and compare — the two-way conversion"`

## Phase 2 — The worker

### Task 7: Schedule

**Files:**
- Create: `trading_algo/worker/__init__.py`, `trading_algo/worker/schedule.py`, `tests/fixtures/workflows_2026-11-14/{paper-trade,fx-paper,day-paper,fx-swarm,monthly-report}.yml` (copied verbatim from `.github/workflows/` at `f386c88`)
- Test: `tests/test_worker_schedule.py`

**Interfaces:**
- Produces:
  - `matches(expr: str, when: datetime) -> bool`: five fields, evaluated in UTC; supports `N`, `*`, `a-b` and `a,b`. Day of week 0 = Sunday, so cron's day of week is `(when.weekday() + 1) % 7`. Raises `ValueError` on a naive datetime or a step (`/`).
  - `next_fire(expr: str, after: datetime) -> datetime`: the first whole minute strictly after `after` that matches, tz-aware UTC.
  - `SCHEDULE: dict[str, str] = {"equity": "30 21 * * 1-5", "fx": "0 23 * * 1-5", "daytrader": "7 0-22 * * 1-5", "swarm": "0 2 1 * *", "monthly_report": "0 3 1 * *", "gitsync": "45 23 * * *"}`
  - `WORKFLOW_OF = {"equity": "paper-trade.yml", "fx": "fx-paper.yml", "daytrader": "day-paper.yml", "swarm": "fx-swarm.yml", "monthly_report": "monthly-report.yml"}`
  - `CATCH_UP: dict[str, timedelta | None]`: 6 hours for every job except `daytrader: None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_schedule_equals_the_workflows():                                    # AC5
    for job, wf in schedule.WORKFLOW_OF.items():
        text = (FIXTURES / wf).read_text()
        assert re.findall(r'cron:\s*"([^"]+)"', text) == [schedule.SCHEDULE[job]]

def test_daytrader_runs_23_times_on_a_weekday_and_never_at_23():
    mon = datetime(2026, 11, 16, tzinfo=UTC)
    hits = [mon + timedelta(minutes=m) for m in range(1440) if schedule.matches(schedule.SCHEDULE["daytrader"], mon + timedelta(minutes=m))]
    assert len(hits) == 23 and all(h.hour != 23 and h.minute == 7 for h in hits)
    sat = datetime(2026, 11, 14, tzinfo=UTC)
    assert not any(schedule.matches(schedule.SCHEDULE["daytrader"], sat + timedelta(minutes=m)) for m in range(1440))

def test_next_fire_examples():
    assert schedule.next_fire("30 21 * * 1-5", datetime(2026, 11, 13, 21, 30, tzinfo=UTC)) == datetime(2026, 11, 16, 21, 30, tzinfo=UTC)
    assert schedule.next_fire("0 2 1 * *", datetime(2026, 11, 14, tzinfo=UTC)) == datetime(2026, 12, 1, 2, 0, tzinfo=UTC)

def test_naive_datetime_is_rejected():
    with pytest.raises(ValueError): schedule.matches("* * * * *", datetime(2026, 11, 16))
```

- [ ] **Step 2: Run them.** `pytest tests/test_worker_schedule.py -v` → FAIL.
- [ ] **Step 3: Implement `schedule.py`.** No new dependency.
- [ ] **Step 4: Run the tests.** `pytest tests/test_worker_schedule.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(worker): UTC schedule copied from the workflows, with a parity test"`

### Task 8: Jobs mirrored from the workflows

**Files:**
- Create: `trading_algo/worker/jobs.py`
- Test: `tests/test_worker_jobs.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Step: argv: tuple[str, ...]; best_effort: bool = False; fallback: tuple[str, ...] | None = None; when: str | None = None`
    - `when` is `"<predicate>:<arg>"`.
  - `@dataclass(frozen=True) class Job: name: str; steps: tuple[Step, ...]; audit: bool`
  - `PREDICATES: dict[str, Callable[[str], bool]] = {"equity_missing": lambda a: not paper_trade.account_exists(a), "equity_exists": paper_trade.account_exists}`
  - `EQUITY_ACCOUNTS = (("full", 100000, "", ""), ("small", 1000, "US", ""), ("ultra", 10000, "", "ultra"), ("experimental", 10000, "", "experimental"))`: verbatim from `paper-trade.yml` `ACCOUNTS`.
  - `FX_BACKTEST_ACCOUNTS = ("matt", "partner", "multiasset", "daytrader")`
  - `SWARM_GENERATIONS, SWARM_POP = 12, 40`
  - `REPORT_ACCOUNTS = ("full", "small", "ultra", "experimental")` and `REPORTS = ("tca", "attribution", "reconcile", "promotion")`
  - `build_jobs(python: str = sys.executable) -> dict[str, Job]`: keys equal `schedule.SCHEDULE`.
- The step order per job (`P` is `python -m trading_algo`):
  - **equity** (audit). For each account in order:
    - init: `P.paper_trade --account N --init --capital C [--regions R] [--profile F]`, with `when="equity_missing:N"`;
    - then `P.engine --once --account N`.

    No dashboard export: that's the site's job now.
  - **fx** (audit). Steps in order:
    1. `P.forex.paper --init`
    2. `rm -rf trading_algo/forex/models`: no carried-over models (design 5.3).
    3. `P.forex.train --seeds 2 --no-ml --models-dir trading_algo/forex/models`, `best_effort`.
    4. `P.forex.engine --once --champions --ml`
    5. For each `FX_BACKTEST_ACCOUNTS`: `P.forex.run_backtest --account A`, `best_effort`.
  - **daytrader** (audit): `P.forex.paper --init`, then `P.forex.engine --once --account daytrader`.
  - **swarm** (no audit): `P.forex.paper --init`, then `P.forex.evolve --all --generations 12 --pop 40`, then `P.forex.champions --all`.
  - **monthly_report** (no audit): `mkdir -p /tmp/reports`. Then for each `REPORT_ACCOUNTS`, all with `when="equity_exists:A"`:
    - `P.tearsheet --account A --out /tmp/reports/tearsheet_A.md` (`best_effort`);
    - `P.tax --account A` with fallback `P.tax --account A --no-dividends` (`best_effort`);
    - for each `REPORTS`: `P.paper_trade --account A --R` (`best_effort`).
  - **gitsync** (no audit): `P.worker.gitsync sync`.

- [ ] **Step 1: Write the failing tests.** One test per job asserts the exact `argv` list sequence, using `build_jobs(python="python")`. Add:

```python
def test_models_are_cleared_before_training():
    argvs = [s.argv for s in jobs.build_jobs("python")["fx"].steps]
    assert argvs.index(("rm", "-rf", "trading_algo/forex/models")) < next(i for i, a in enumerate(argvs) if "trading_algo.forex.train" in a)

def test_equity_accounts_match_the_workflow():
    acc = json.loads(re.search(r"ACCOUNTS: '(.+)'", (FIXTURES / "paper-trade.yml").read_text()).group(1))
    assert tuple((a["name"], a["capital"], a["regions"], a["profile"]) for a in acc) == jobs.EQUITY_ACCOUNTS
```

- [ ] **Step 2: Run them.** `pytest tests/test_worker_jobs.py -v` → FAIL.
- [ ] **Step 3: Implement `jobs.py`.**
- [ ] **Step 4: Run the tests.** `pytest tests/test_worker_jobs.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(worker): the five jobs, step for step as the workflows run them"`

### Task 9: Running one job

**Files:**
- Create: `trading_algo/worker/runner.py`
- Test: `tests/test_worker_runner.py`

**Interfaces:**
- Consumes: `Job`, `Step`, `PREDICATES` (Task 8); `pg_store` (Task 1); `notifications.notify(event, message, level="info", **fields)` (`notifications.py:99`).
- Produces:
  - `LOG_CAP = 200_000`: the number of characters of output tail kept in `job_runs.log`.
  - `@dataclass class RunResult: status: str; verdict: str | None; log: str`
  - `audit(python: str, cwd: str | None, env: dict | None, out: list[str]) -> str`. Runs `P.verify` (the report; alerts on) then `P.verify --strict --no-alert`. Returns `"pass"` on exit 0, `"error"` on exit 1, `"unknown"` otherwise.
  - `run_job(job: Job, slot: datetime, *, conn=None, python: str = sys.executable, cwd: str | None = None, env: dict | None = None, audit_fn=audit, manual: bool = False) -> RunResult | None`. `conn` defaults to `pg_store.shared()`. In order:
    1. Claim `(job, slot)` in `job_runs`; return `None` on `UniqueViolation`.
    2. Run the steps in order:
       - skip a step whose `when` predicate is false;
       - on a failure with `fallback`, run the fallback;
       - a failed `best_effort` step continues;
       - any other failure stops the remaining steps (bash `-e`, as the workflows do today).
    3. If `job.audit`, run the audit even after a failure.
    4. Record `finished_at`, `status`, `verdict` and the last `LOG_CAP` characters.
    5. On `status == "failed"` or `verdict == "error"`, call `notify("worker_job_failed", <plain-English message naming the job and slot>, level="error", job=..., slot=...)`.
  - Output from every subprocess goes to the worker's own stdout (so Railway's logs keep it) and into the log buffer. Both go through `redact_secrets(text: str) -> str` first. It replaces the value (8 characters or more) of every environment variable whose name matches `SECRET|TOKEN|PASSWORD|DATABASE_URL|API_KEY|WEBHOOK` with `[redacted]`. The Runs page shows these logs.
  - If the claim itself fails because the database is unreachable, don't run the job. Call `notify("worker_db_unreachable", ..., level="error")` and return `RunResult("failed", None, <reason>)`.

- [ ] **Step 1: Write the failing tests.** Fake steps use `("python", "-c", "...")`, and `audit_fn` is injected.

```python
def test_success_records_ok_and_pass(pg_backend): ...
def test_failing_step_stops_the_job_but_audit_still_runs(pg_backend): ...   # third step never runs; audit called once
def test_best_effort_failure_continues(pg_backend): ...
def test_fallback_runs_when_the_primary_fails(pg_backend): ...
def test_false_predicate_skips_the_step(pg_backend, monkeypatch): ...
def test_same_slot_twice_returns_none(pg_backend): ...                      # AC8 (slot side)
def test_log_keeps_only_the_tail(pg_backend): ...                           # step prints LOG_CAP + 10 chars → stored log is the last LOG_CAP
def test_failure_sends_one_alert(pg_backend, monkeypatch): ...
def test_secrets_are_redacted_from_the_stored_log(pg_backend, monkeypatch): ...   # step prints $GITHUB_TOKEN → stored log has [redacted], not the token
def test_db_unreachable_skips_and_alerts(monkeypatch):                     # Review Focus 2
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    r = runner.run_job(FAKE_JOB, SLOT)
    assert r.status == "failed" and SENT[-1]["event"] == "worker_db_unreachable" and not FAKE_STEP_RAN
```

- [ ] **Step 2: Run them.** `pytest tests/test_worker_runner.py -v` → FAIL.
- [ ] **Step 3: Implement `runner.py`.**
- [ ] **Step 4: Run the tests.** `pytest tests/test_worker_runner.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(worker): run a job — claim the slot, run, audit, record, alert"`

### Task 10: The loop

**Files:**
- Create: `trading_algo/worker/__main__.py`
- Test: `tests/test_worker_loop.py`

**Interfaces:**
- Consumes: `schedule.*` (Task 7), `build_jobs` (Task 8), `run_job` (Task 9), `pg_store.try_leader/migrate/shared`.
- Produces:
  - `mode() -> str`: `os.environ.get("WORKER_MODE", "trial")`; anything other than `"live"` counts as trial.
  - `active_jobs() -> list[str]`: `SCHEDULE` keys, minus `gitsync` in trial mode.
  - `last_slots(conn) -> dict[str, datetime | None]`: `max(slot)` per job from `job_runs`.
  - `due_catchups(now: datetime, last: dict[str, datetime | None], jobs: list[str]) -> list[tuple[str, datetime]]`. For each job with a `CATCH_UP` window: the most recent slot at or before `now` and within the window, if it differs from `last[job]`.
  - `mark_abandoned(conn) -> list[tuple[str, datetime]]`: sets every `running` row to `abandoned` and returns them. Only safe while holding the leader lock.
  - `next_due(now: datetime, jobs: list[str]) -> tuple[datetime, list[str]]`: the soonest `next_fire` across jobs, and every job due at that minute, in `SCHEDULE` order.
  - `main(argv=None) -> int`:
    - `python -m trading_algo.worker` runs the loop:
      1. `migrate`.
      2. Wait for leadership: `try_leader` every 30 s, logging "waiting for the previous worker to stop".
      3. `mark_abandoned`; alert each one with `notify("worker_job_interrupted", "<job> at <slot> was cut off by a restart. It was not re-run; run it by hand if needed: railway ssh --service worker -- python -m trading_algo.worker run <job>", level="error")`.
      4. Run catch-ups.
      5. Forever: sleep until `next_due`, then run the due jobs one at a time, catching and logging any exception so the loop survives.
    - `python -m trading_algo.worker run <job>` runs one job now, with `slot` = the current minute and `manual=True`.
    - `--max-iter N` is for tests.

- [ ] **Step 1: Write the failing tests**

```python
MON_2300 = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)
def test_catchup_runs_a_missed_daily_job_within_6h():
    assert ("equity", datetime(2026, 11, 16, 21, 30, tzinfo=UTC)) in loop.due_catchups(MON_2300, {"equity": datetime(2026, 11, 13, 21, 30, tzinfo=UTC)}, ["equity"])
def test_no_catchup_after_6h():
    assert loop.due_catchups(datetime(2026, 11, 17, 4, 0, tzinfo=UTC), {"equity": None}, ["equity"]) == []
def test_no_catchup_for_the_day_trader(): ...
def test_no_catchup_when_the_slot_is_already_recorded(): ...
def test_startup_marks_running_rows_abandoned_and_alerts(pg_backend, monkeypatch): ...   # Review Focus 1: row → 'abandoned', one alert, job NOT re-run
def test_second_worker_waits_for_leadership(pg_backend): ...                             # AC8: worker B blocks until worker A's connection closes
def test_trial_mode_never_schedules_gitsync(monkeypatch):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    assert "gitsync" not in loop.active_jobs()
def test_loop_survives_a_crashing_job(pg_backend, monkeypatch): ...                      # Review Focus 2: first job raises, second still runs
```

- [ ] **Step 2: Run them.** `pytest tests/test_worker_loop.py -v` → FAIL.
- [ ] **Step 3: Implement `__main__.py`.** Sleep with `time.sleep` in chunks of at most 60 s, so a SIGTERM from a Railway deploy is handled promptly: exit 0 between jobs, and let a running subprocess finish or be killed (its run then becomes "abandoned" on the next start).
- [ ] **Step 4: Run the tests.** `pytest tests/test_worker_loop.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(worker): the loop — one leader, catch-up, one job at a time"`

### Task 11: Nightly export to `main`, and bootstrap from `main`

**Files:**
- Create: `trading_algo/worker/gitsync.py`
- Test: `tests/test_worker_gitsync.py`

**Interfaces:**
- Consumes: `state_io.import_dir/export_dir` (Task 6).
- Produces:
  - `REPO = "mattfanning90-sudo/Trading-Algo"`
  - `remote_url() -> str`: `https://x-access-token:${GITHUB_TOKEN}@github.com/<REPO>.git` when the token is set, else the public URL. The token is never printed; every log line goes through `redact(text) -> str`.
  - `checkout(workdir: str, remote: str) -> None`: `git clone --depth 1 --branch main` if missing, else `git fetch origin main && git reset --hard origin/main`.
  - `sync(workdir: str, *, remote: str | None = None, push: bool = True) -> str`. Returns `"committed"` or `"no-change"`. In order:
    1. `checkout`.
    2. `import_dir(workdir/state, git_owned_only=True)`.
    3. `export_dir(workdir/state)`.
    4. `git add state/`; if nothing is staged, return `"no-change"`.
    5. Commit as author `trading-algo-worker <noreply@users.noreply.github.com>` with message `chore(state): nightly export from Railway [skip ci]`.
    6. Push. On rejection, `git pull --rebase origin main` and retry, 3 attempts in total. **Never `--force`.** If all 3 fail: `notify("worker_gitsync_failed", ..., level="error")` and raise.
  - `bootstrap(workdir: str, *, remote: str | None = None, replace: bool) -> dict[str, int]`: `checkout`, then `import_dir(workdir/state, replace=replace)`.
  - `main(argv) -> int`: `python -m trading_algo.worker.gitsync sync | bootstrap [--replace]`. `workdir` defaults to `/tmp/trading-algo-repo`. `sync` refuses (exit 2, plain message) unless `WORKER_MODE=live`.

- [ ] **Step 1: Write the failing tests.** Use a local bare repo as the remote, seeded with a commit containing a small `state/` directory (one equity book, one FX book, `champions_matt.json`, `permtest_matt.json`).

```python
def test_sync_commits_worker_files_and_leaves_git_owned_alone(pg_backend, bare_remote, tmp_path, monkeypatch): ...
    # after changing a book in Postgres: result == "committed"; remote HEAD message endswith "[skip ci]";
    # permtest_matt.json byte-identical to the seeded one; paper_books.db + paper_state_full.json both updated
def test_second_sync_is_no_change(...): ...
def test_git_owned_doc_changed_on_main_is_imported(...): ...
def test_push_race_rebases_never_forces(...): ...                            # Review Focus 3: a hook commits to the remote between fetch and push; final remote history contains both commits
def test_token_never_appears_in_output(capsys, monkeypatch): ...
def test_sync_refuses_in_trial_mode(monkeypatch): ...
```

- [ ] **Step 2: Run them.** `pytest tests/test_worker_gitsync.py -v` → FAIL.
- [ ] **Step 3: Implement `gitsync.py`.**
- [ ] **Step 4: Run the tests.** `pytest tests/test_worker_gitsync.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(worker): nightly export to main and bootstrap from main"`

### Task 12: Run history

**Files:**
- Create: `trading_algo/worker/history.py`
- Test: `tests/test_worker_history.py`

**Interfaces:**
- Consumes: `job_runs` (Task 1), `schedule.SCHEDULE` and `next_fire` (Task 7).
- Produces (`history`):
  - `punctuality(conn, since: datetime) -> list[dict]`: one row per run with `job, slot, started_at, delay_minutes, status, verdict`.
  - `daytrader_counts(conn, since: datetime) -> dict[date, int]`: weekdays only.
  - `trial_verdict(rows, counts) -> list[str]`: the failures against the trial bar (any delay over 10 minutes; any weekday with fewer than 23 day-trader runs). Empty means pass.
  - `job_health(conn, now: datetime) -> list[dict]`: per job, `{"job", "state", "last_slot", "last_status"}`. `state` is one of `ok` / `late` (no start 15 or more minutes after a slot) / `missed` (none 2 hours or more after) / `failed`. Used by the Runs page (Task 15) and the home screen (Task 21).
  - CLI: `python -m trading_algo.worker.history --since 2026-11-17` prints the table and `TRIAL PASS` or the failure lines.
  - `recent_runs(conn, limit: int = 200) -> list[dict]`: newest first, each `{"job", "slot", "started_at", "finished_at", "delay_minutes", "status", "verdict", "manual", "log"}`. Used by the Runs page.

- [ ] **Step 1: Write the failing tests** against seeded `job_runs` rows:
  - `test_on_time_run_passes`;
  - `test_twelve_minutes_late_is_flagged` (`trial_verdict` names the job and slot);
  - `test_a_weekday_with_22_daytrader_runs_is_flagged`;
  - `test_no_run_two_hours_after_a_slot_is_missed`;
  - `test_recent_runs_are_newest_first_and_capped`.
- [ ] **Step 2: Run them.** `pytest tests/test_worker_history.py -v` → FAIL.
- [ ] **Step 3: Implement `history.py`.**
- [ ] **Step 4: Run them.** `pytest tests/test_worker_history.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(worker): run history — punctuality, day-trader counts, job health"`

## Phase 3 — The website

### Task 13: Public, read-only, and prices shared

**Files:**
- Create: `trading_algo/dashboard/price_cache.py`
- Modify:
  - `trading_algo/dashboard/server.py`: `do_GET` around 149; add a method-not-allowed handler; `serve` around 186.
  - `trading_algo/dashboard/__main__.py`: add `--public`.
  - `trading_algo/dashboard/api.py`: route `build_snapshot`'s `paper_trade.latest_region_data(region, synthetic)` call (around 245) through the cache.
- Test: `tests/test_dashboard_public.py`

**Interfaces:**
- Produces (`price_cache`):
  - `TTL_SECONDS = 900`
  - `region_data(region, synthetic: bool, *, loader=paper_trade.latest_region_data, clock=time.monotonic) -> tuple[pd.DataFrame, pd.Series]`. Returns the cached `(prices, index_px)` for `region.key` while it is younger than `TTL_SECONDS`, otherwise calls `loader` once. Single-flight per region: a per-key lock, so callers arriving while a load is in progress wait for that load instead of starting their own. A loader exception is not cached; the next caller retries. `synthetic=True` bypasses the cache.
  - `clear() -> None`: for tests.
- Server:
  - `--public` (CLI) sets `public=True`, passed through as `serve(..., public: bool = False)` and `create_server(..., public=False)`.
  - `serve()`: a non-loopback host with `public=False` raises `SystemExit("Refusing to start on <host>: pass --public to serve this site to the internet on purpose.")`. Loopback without `--public` behaves exactly as today.
  - `do_POST`, `do_PUT`, `do_DELETE` and `do_PATCH` → `405` with `Allow: GET, HEAD`. Task 15 adds the one exception, `POST /login`.
  - `GET /healthz` → `200 ok`, touching neither the database nor market data. Route it before the static-file lookup.
  - Response hygiene: in `_send`/`_json`, before writing, if the body contains the value of any environment variable whose name matches `SECRET|TOKEN|PASSWORD|DATABASE_URL|API_KEY|WEBHOOK` (values of 8 characters or more), replace the body with `500 {"error": "response withheld"}` and log the variable *name* only. This is a last-resort net; the test proves it never fires on real responses.

- [ ] **Step 1: Write the failing tests.** Start the server on `127.0.0.1:0` in a thread.

```python
def test_every_page_is_open(site): ...                       # "/", "/index.html", "/api/overview", "/api/meta" → 200
def test_healthz_is_ok_without_db_or_data(site, monkeypatch): ...   # loader and pg_store patched to raise; /healthz still 200 "ok"
def test_writes_are_not_allowed(site):
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        r = request(site, method, "/api/overview")
        assert r.status == 405 and r.headers["Allow"] == "GET, HEAD"
def test_public_bind_needs_the_public_flag():
    with pytest.raises(SystemExit, match="--public"): server.serve(host="0.0.0.0", port=0)
def test_many_visitors_share_one_download(monkeypatch):            # Review Focus 4
    calls = []; loader = lambda region, s: calls.append(region.key) or FAKE
    for _ in range(10): price_cache.region_data(REGION_US, False, loader=loader, clock=lambda: 100.0)
    assert calls == ["US"]
    price_cache.region_data(REGION_US, False, loader=loader, clock=lambda: 100.0 + 901)
    assert calls == ["US", "US"]
def test_simultaneous_first_visits_download_once(monkeypatch): ...  # 5 threads, slow loader (0.3 s) → loader called once
def test_a_failed_download_is_not_cached(monkeypatch): ...
def test_classic_view_goes_through_the_cache(site, monkeypatch): ...   # 10 GETs of the equity account route → latest_region_data called once per region
def test_no_secret_in_any_response(site, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "x" * 30); monkeypatch.setenv("DATABASE_URL", "postgresql://u:supersecretpw@h/db")  # pragma: allowlist secret
    for path in ("/", "/api/overview", "/api/meta", "/api/account/FULL", "/healthz"):
        body = get(site, path).read().decode()
        assert "ghp_" not in body and "supersecretpw" not in body
def test_path_traversal_is_still_404(site): ...
```

- [ ] **Step 2: Run them.** `pytest tests/test_dashboard_public.py -v` → FAIL.
- [ ] **Step 3: Implement** `price_cache.py`, the server changes and the `api.py` reroute. Grep for any other per-request market-data fetch the website serves (for example `fx_api`, `overview`) and route it through `price_cache` the same way. If one can't be cached this simply, stop and report it.
- [ ] **Step 4: Run the tests.** `pytest tests/test_dashboard_public.py -v` → PASS. Then `pytest -q`, which covers `test_dashboard*.py` and `test_desktop.py` → no regressions.
- [ ] **Step 5: Commit.** `git commit -m "feat(dashboard): public on purpose, read-only, prices shared through a 15-minute cache"`

### Task 14: The website's database login can only read

**Files:**
- Modify: `trading_algo/pg_store.py` (`migrate`)
- Test: `tests/test_pg_web_role.py`

**Interfaces:**
- `migrate(conn)`: when `WEB_DB_PASSWORD` is set, it creates role `os.environ.get("WEB_DB_ROLE", "web_ro")` with `LOGIN`, or runs `ALTER ROLE ... PASSWORD` if the role already exists. It grants `USAGE` on the current schema and `SELECT` on `books`, `docs` and `job_runs`. Nothing else.
- If Railway's database user turns out to lack `CREATEROLE` during Task 18, stop and tell Matt. The fallback (the website uses the main user, so AC7 is waived) is his decision.

- [ ] **Step 1: Write the failing test** (AC7). It uses a unique role name per test and drops the role at teardown.

```python
def test_web_role_reads_but_cannot_write_anything(pg_backend, monkeypatch):
    monkeypatch.setenv("WEB_DB_ROLE", role); monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    pg_store.migrate(pg_store.shared())
    web = pg_store.connect(url_with_user(role, "pw"))
    for table in ("books", "docs", "job_runs"):
        web.execute(f"SELECT * FROM {table}")
    for stmt in ("INSERT INTO books (store, account, state) VALUES ('x', 'y', '{}')",
                 "INSERT INTO docs (key, owner, body) VALUES ('k', 'worker', '{}')",
                 "INSERT INTO job_runs (job, slot) VALUES ('fx', now())"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege): web.execute(stmt)
```

- [ ] **Step 2: Run it.** `pytest tests/test_pg_web_role.py -v` → FAIL.
- [ ] **Step 3: Implement** the role grants in `migrate`.
- [ ] **Step 4: Run it.** `pytest tests/test_pg_web_role.py -v` → PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(storage): a read-only database login for the website"`

### Task 15: Matt's login and the Runs page

**Files:**
- Create: `trading_algo/dashboard/auth.py`, `trading_algo/dashboard/static/login.html`, `trading_algo/dashboard/static/runs.html`
- Modify: `trading_algo/dashboard/server.py` (owner gate, `/login`, `/logout`, `/runs`, `/api/runs`; a footer "Sign in" link in the served pages)
- Test: `tests/test_dashboard_login.py`

**Interfaces:**
- Consumes: `history.recent_runs` (Task 12); Task 13's server (`--public`, 405 rule, secret net).
- Produces (`auth`):
  - `COOKIE = "ta_session"`, `SESSION_SECONDS = 30 * 86400`, `OWNER_PATHS = frozenset({"/runs", "/api/runs"})`
  - `configured() -> bool`: true when both `SITE_PASSWORD` and `SESSION_SECRET` are set.
  - `password_ok(given: str) -> bool`: `hmac.compare_digest`.
  - `make_token(now: float) -> str`: `f"{expiry}.{hmac_sha256(key, str(expiry))}"`, where `key = sha256(SESSION_SECRET + "\0" + SITE_PASSWORD)`. Changing either value logs everyone out.
  - `token_ok(token: str | None, now: float) -> bool`
  - `cookie_header(token: str) -> str`: `"ta_session=<t>; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Lax"`
- Server:
  - Visitor routes are unchanged and open.
  - `OWNER_PATHS` without a valid cookie: `/api/runs` gets `401 {"error": "sign in to see this"}`; `/runs` gets `303 /login`. When `auth.configured()` is false, both return `404`.
  - `GET /login` serves `login.html`. `POST /login` (form `password=`, body capped at 4 KB) is the only write the server accepts. Right password → `303 /runs` plus `Set-Cookie`. Wrong → `303 /login?failed=1` after a 1-second pause.
  - `GET /logout` clears the cookie and sends `303 /`.
  - `GET /api/runs` returns `{"runs": history.recent_runs(pg_store.shared())}` with ISO times.
- `runs.html`: one plain table, newest first. Columns: Job · Due (Sydney time, UTC in brackets) · Started · Late by · Result · Audit. Clicking a row shows its log. Result words, exact: `On time`, `Late`, `Failed`, `Interrupted`, `Running`. Audit words: `Passed`, `Problem found`, `Not checked`.
- `login.html` copy, exact: title `Momentum — sign in`; label `Password`; button `Sign in`; on `?failed=1`, `That password didn't match. Try again.` A dark background and no external assets.
- Footer link on the visitor pages: `Sign in`, small, bottom right, linking to `/login`.

- [ ] **Step 1: Write the failing tests.** The server runs on `127.0.0.1:0` with both variables set; `history.recent_runs` is patched to return two rows.

```python
def test_visitor_pages_stay_open(site): ...                         # "/", "/api/overview" → 200 without a cookie
def test_runs_page_needs_sign_in(site): ...                          # /runs → 303 /login; /api/runs → 401
def test_wrong_password_gets_no_cookie(site): ...
def test_right_password_sets_a_secure_cookie_and_opens_runs(site): ...   # Set-Cookie has HttpOnly, Secure, SameSite=Lax; /api/runs → 200 with 2 runs
def test_expired_or_forged_token_is_refused(): ...
def test_rotating_password_invalidates_sessions(monkeypatch): ...
def test_logout_clears_the_cookie(site): ...
def test_runs_page_absent_when_login_not_configured(monkeypatch): ...    # both vars unset → /runs and /api/runs → 404; "/" → 200
def test_post_to_anything_but_login_is_405(site): ...
```

- [ ] **Step 2: Run them.** `pytest tests/test_dashboard_login.py -v` → FAIL.
- [ ] **Step 3: Implement** `auth.py`, the two pages and the server changes.
- [ ] **Step 4: Run the tests.** `pytest tests/test_dashboard_login.py tests/test_dashboard_public.py -v` → PASS. Then `pytest -q` → no regressions.
- [ ] **Step 5: Commit.** `git commit -m "feat(dashboard): Matt's sign-in and the Runs page; visitor pages stay open"`

## Phase 4 — Packaging and the public site

### Task 16: Image and Railway config

**Files:**
- Create: `Dockerfile`, `.dockerignore`, `deploy/start-web.sh`, `.railway/railway.ts` (via `railway config init`, then edited)
- Test: `tests/test_deploy_config.py`

**Interfaces / exact values:**
- `Dockerfile`:
  - `FROM python:3.11-slim`;
  - `apt-get install -y --no-install-recommends tzdata git`;
  - `WORKDIR /app`;
  - `pip install --no-cache-dir -r requirements.txt`;
  - `COPY . .`;
  - `ENV PYTHONUNBUFFERED=1`.

  No `CMD`; each service sets its own start command.
- `.dockerignore` lines: `state/`, `.git/`, `.claude/`, `outputs/`, `obsidian/`, `public/`, `**/__pycache__/`, `**/.cache/`.
- `deploy/start-web.sh`: `exec python -m trading_algo.dashboard --account full --public --host 0.0.0.0 --port "${PORT:?PORT not set}"`.
- **Railway's project file, not `railway.json`.** Railway's "Config as Code" (`railway.json` / `railway.toml`) is deprecated. New services can't use it, and existing files stop being read on 2026-12-01. Its replacement is Infrastructure as Code: one project file at `.railway/railway.ts` (TypeScript is generally available; Python is beta). See [docs.railway.com/infrastructure-as-code](https://docs.railway.com/infrastructure-as-code); read 2026-11-14, and `railway 5.74.0` has the `railway config init|plan|apply|pull` commands. The file declares, using `defineRailway`, `project`, `service` and `postgres` from `"railway/iac"`:
  - `postgres("postgres")`;
  - `service("web", { start: "sh deploy/start-web.sh", healthcheck: "/healthz", env: {...} })`;
  - `service("worker", { start: "python -m trading_algo.worker", env: { DATABASE_URL: db.env.DATABASE_URL, WORKER_MODE: "trial", ... } })`.

  Secrets are never written into the file: use `preserve()` for values set in the dashboard. Railway builds with the `Dockerfile` automatically when one is present.
- **Settings the docs don't show how to express in the file.** These are watch paths, restart policy and the Postgres TCP proxy. Check the current IaC reference first (see "Docs first" in Global Constraints). If the file can't express one, set it in the service's settings in the dashboard during Task 18 and record that in `deploy/README.md`. Required values:
  - restart policy: web `ON_FAILURE`, worker `ALWAYS`;
  - watch paths for both: `trading_algo/**`, `deploy/**`, `.railway/**`, `Dockerfile`, `requirements.txt`, with **never** `state/`. This is what stops the nightly `state/` commit from redeploying, and so restarting, the worker;
  - Postgres TCP proxy: off.

- [ ] **Step 1: Write the failing tests.** Check that `.dockerignore` contains `state/`; the Dockerfile installs `tzdata` and `git` on `python:3.11-slim`; `.railway/railway.ts` declares the `web` and `worker` services and `postgres`, with the two start commands and `/healthz` as above (string checks); and no file in the repo contains `railway.json` or `railway.toml`.
- [ ] **Step 2: Run them.** `pytest tests/test_deploy_config.py -v` → FAIL.
- [ ] **Step 3: Create the files.**
- [ ] **Step 4: Run the tests and build the image.** `pytest tests/test_deploy_config.py -v` → PASS. Then:
  `docker build -t trading-algo:test . && docker run --rm trading-algo:test python -c "import os, zoneinfo, psycopg, trading_algo.worker.runner; zoneinfo.ZoneInfo('Australia/Sydney'); assert not os.path.exists('/app/state')"` → exit 0 (AC4, second half).
  Then `docker run --rm -d -p 8787:8787 -e PORT=8787 --name ta-web trading-algo:test sh deploy/start-web.sh && sleep 3 && curl -fsS localhost:8787/healthz && docker rm -f ta-web` → prints `ok`.
- [ ] **Step 5: Preview against Railway (read-only), then commit.** Run `railway config plan` from the worktree. It must parse and list the three resources. It changes nothing; applying waits for Task 18 and Matt's go. If no project is linked yet, skip the preview and note it for Task 18. Then commit with `git commit -m "build: one image for web and worker; Railway project file"`.

### Task 17: The public site rebuilds daily from `main`

**Files:**
- Create: `.github/workflows/publish-site.yml`
- Modify: `trading_algo/dashboard/export.py` (the `--site` landing page)
- Test: `tests/test_publish_site.py`

**Interfaces:**
- `export.data_as_of() -> str | None`: the newest `equity_history` stamp across all books, read through `books.names`/`books.peek`.
- The `--site` landing page contains the exact line `Data as of {as_of} (UTC). Updated once a day.` When there are no books it shows `No data yet.` When the env var `LIVE_SITE_URL` is set, it adds `Live version: <a href="{url}">{url}</a>`.
- `publish-site.yml`:
  - `on: workflow_dispatch` only. The daily `schedule: - cron: "30 1 * * *"` is added at the switch (Task 20), because before then the book workflows still publish Pages.
  - The job checks out `main`, sets up Python 3.11, installs `requirements.txt`, and runs `bash scripts/build_site.sh` with `MOMENTUM_STATE_DIR` and `FX_STATE_DIR` set to `${{ github.workspace }}/state` and `NEWS_API_KEY` from secrets.
  - It then runs `upload-pages-artifact@v5` and `deploy-pages@v5` in concurrency group `github-pages`, with permissions `pages: write` and `id-token: write`. It makes no commit.

- [ ] **Step 1: Write the failing tests.** `test_landing_page_says_how_old_the_data_is`: a synthetic state directory has one book whose last mark is `2026-11-13`; the `--site` output contains `Data as of 2026-11-13 (UTC). Updated once a day.` Also `test_publish_site_workflow_has_no_schedule_before_the_switch` (parse the YAML: `schedule` absent; `deploy-pages` present).
- [ ] **Step 2: Run them.** `pytest tests/test_publish_site.py -v` → FAIL.
- [ ] **Step 3: Implement** `data_as_of`, the banner and the workflow.
- [ ] **Step 4: Run the tests.** `pytest tests/test_publish_site.py -v` → PASS. Then `pytest -q` → no regressions.
- [ ] **Step 5: Commit.** `git commit -m "feat(site): the public site says how old its data is; daily publish workflow (dispatch-only until the switch)"`

## Phase 5 — Provision, trial, switch (operational; Claude does these directly, not subagents)

Railway CLI flags below were written against `railway 5.74.0`. Check each with `railway <cmd> --help` before running it (for example how `ssh` takes a service and a command); where they differ, follow the CLI and note it in `deploy/README.md`.

### Task 18: Provision Railway in trial mode — **needs Matt's go (it creates paid resources)**

**Files:** Create `deploy/README.md`, the runbook, filled in as the steps are done.

- [ ] **Step 1: Ask Matt for the go.** Record the date and his words in `deploy/README.md`.
- [ ] **Step 2: Create the project.** `railway init --name trading-algo`; the database comes from the project file in step 3. Then Matt does three things in the Railway dashboard:
  - set the region to US West on every service;
  - on the Postgres service, open Backups and tick Daily, Weekly and Monthly;
  - on the Postgres service, open Settings → Networking and **remove the TCP proxy**, so the database has no public address.

  Confirm afterwards with `railway variables --service Postgres` that `DATABASE_PUBLIC_URL` is gone or unusable.
- [ ] **Step 3: Create the services from the project file.** Run `railway config plan`, check that the plan creates exactly `web`, `worker` and `postgres` and nothing else, then run `railway config apply`. Set any settings the file can't express (Task 16) in the dashboard.
- [ ] **Step 4: Set the variables.** Generated secrets come from `python -c "import secrets; print(secrets.token_urlsafe(32))"` and are never echoed into logs or the repo.
  - **worker:** `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `WORKER_MODE=trial`, `WEB_DB_PASSWORD=<generated>`, `TIINGO_API_SECRET=<same value as the GitHub secret; Matt pastes it>`. **Not** set in trial: `ALERT_WEBHOOK_URL` and `GITHUB_TOKEN`.
  - **web:** `DATABASE_URL=postgresql://web_ro:${{worker.WEB_DB_PASSWORD}}@${{Postgres.PGHOST}}:${{Postgres.PGPORT}}/${{Postgres.PGDATABASE}}`, `TIINGO_API_SECRET`, `SESSION_SECRET=<generated>`. **Matt sets `SITE_PASSWORD` himself in the dashboard**, so Claude never sees it.
- [ ] **Step 5: Deploy and seed.**
  1. Deploy the worker from the worktree with `railway up --service worker` (nothing is pushed to GitHub).
  2. Check `railway logs --service worker`: it shows the migration and "next job …".
  3. Seed the trial books from `main` with `railway ssh --service worker -- python -m trading_algo.worker.gitsync bootstrap --replace`, which prints the book and doc counts.
  4. Deploy the website with `railway up --service web`, then run `railway domain --service web`.
- [ ] **Step 6: Check that it works.**
  - `curl -fsS https://<domain>/healthz` prints `ok`.
  - `curl -s -o /dev/null -w "%{http_code}" https://<domain>/api/overview` prints `200`, and `curl -s -o /dev/null -w "%{http_code}" -X POST https://<domain>/api/overview` prints `405`, and `curl -s -o /dev/null -w "%{http_code}" https://<domain>/api/runs` prints `401`. Matt signs in and sees the Runs page.
  - Matt logs in and sees all 8 books with the same equity as `main`'s `state/`.
  - If Task 14's role creation failed for lack of `CREATEROLE`, stop and ask Matt (Task 14 note).
- [ ] **Step 7: Commit the runbook.** `git commit -m "docs(deploy): runbook — provisioning and trial mode"`

### Task 19: Trial week, report, and the way back rehearsed

**Files:**
- Create: `scripts/check_asx_partial_bars.py`, `docs/superpowers/specs/2026-11-14-railway-hosting-trial.md`

- [ ] **Step 1: Confirm `history` is in the image.** It was built in Task 12. `railway ssh --service worker -- python -m trading_algo.worker.history --help` prints its usage.
- [ ] **Step 2: Run the trial for at least 3 consecutive weekdays.** Redeploy the worker (`railway up --service worker`) so `history` is in the image. Each morning (AEST):
  - `railway ssh --service worker -- python -m trading_algo.worker.history --since <trial start>`;
  - `railway logs --service worker | grep -i -E "403|429|rate.?limit|timed out"` for Yahoo problems;
  - note peak memory from the service's Metrics tab (Matt reads it if the CLI can't).
- [ ] **Step 3: Check the ASX half-day theory.** `scripts/check_asx_partial_bars.py` reads `gh run list --workflow paper-trade.yml --json createdAt,headSha` for the trial week. For each run it loads that commit's `state/paper_state_full.json` and the ASX sleeve's newest saved price date. It flags a run that started between 23:00 and 05:00 UTC (ASX trading hours, Sydney daylight time) whose price date equals that run's Sydney calendar date: a half-finished day. It prints one line per run and a count. Record the result. It confirms or refutes the design's "likely".
- [ ] **Step 4: Rehearse the way back.**
  1. Export the trial books with `railway ssh --service worker -- sh -c 'python -m trading_algo.state_io export --to /tmp/x && tar czf - -C /tmp/x .' > /tmp/railway-export.tgz`, then unpack it into a scratch directory.
  2. With `MOMENTUM_STATE_DIR` and `FX_STATE_DIR` pointing there and `DATABASE_URL` unset, run `python -m trading_algo.paper_trade --account full`, `python -m trading_algo.forex.paper --account matt` and `python -m trading_algo.verify`. All must finish without a traceback. This proves GitHub's code can carry on from an export.
- [ ] **Step 5: Measure cost.** From Railway's usage page (Matt reads it if the CLI can't), take the trial week's spend and turn it into a monthly estimate.
- [ ] **Step 6: Write the trial note and report to Matt.** Write `…-trial.md` with: the punctuality table, the `TRIAL PASS`/failure lines, Yahoo errors, peak memory, the cost estimate, the ASX half-day finding, and the rehearsal result. Commit it, then report to Matt in plain English (AC9). Ask for the switch only if everything passed.

### Task 20: The switch — **done 2026-12-19** (go: "Do it all yourself")

What was done is recorded in `deploy/README.md`. Two differences from the steps below: the worker signs in with a one-repo deploy key instead of a personal token, and the Tiingo and alert keys are not set.

- [ ] **Step 1: Matt's go** (recorded in `deploy/README.md`), then merge and push. Merge `feat/railway-hosting` to `main` and push (CLAUDE.md: ask before pushing; this go covers it).
- [ ] **Step 2: Stop GitHub writing books.** `for w in paper-trade fx-paper day-paper fx-swarm monthly-report; do gh workflow disable $w.yml; done`. Commit the removal of their `schedule:` blocks (the files stay, for the way back). Wait until `gh run list --status in_progress` shows none of the five.
- [ ] **Step 3: Back up.** `git tag pre-railway origin/main && git push origin pre-railway`. Save the trial `history` output into the trial note.
- [ ] **Step 4: Seed the live books.** `railway ssh --service worker -- python -m trading_algo.worker.gitsync bootstrap --replace`. This clears the trial books and runs, and imports `main`.
- [ ] **Step 5: Check every book against `main`.**
  1. Export from the worker as in Task 19 step 4, into `/tmp/live-check`.
  2. Run `git -C <checkout of main> archive HEAD state | tar x -C /tmp/main-state`.
  3. Run `python -m trading_algo.state_io compare /tmp/main-state/state /tmp/live-check`. It must exit 0.
- [ ] **Step 6: Go live.**
  - Matt creates a fine-grained GitHub token (this repo only, Contents: read and write) and pastes it into the worker's `GITHUB_TOKEN` in Railway.
  - Set `WORKER_MODE=live` and `ALERT_WEBHOOK_URL` (the same value as the GitHub secret).
  - Connect both services to the GitHub repo's `main` branch (the watch patterns in their config apply).
  - Redeploy both, and confirm in the logs: leader acquired, next job time.
- [ ] **Step 7: Public site schedule.** Add `schedule: - cron: "30 1 * * *"` and `env: LIVE_SITE_URL: https://<railway domain>` to `publish-site.yml`, commit, push, and run it once by hand with `gh workflow run publish-site.yml`. The Pages landing page then shows "Data as of …".
- [ ] **Step 8: Docs.** Update:
  - `CLAUDE.md`: the Overview line "runs on GitHub Actions" becomes Railway; add a Commands block for `worker`, `state_io` and `gitsync`.
  - `docs/README.md`: the catalogue rows.
  - `obsidian/Infrastructure/Railway Deployment.md`: `status: live`, plus a "what was built" pointer to this plan.

  Commit and push.
- [ ] **Step 9: Next weekday, check AC10.** The nightly commit `chore(state): nightly export from Railway [skip ci]` is on `main`. Run `state_io compare` between that commit's `state/` and a fresh worker export; it must exit 0. Report to Matt.
- [ ] **The way back** (in `deploy/README.md`, rehearsed in Task 19):
  1. `railway down --service worker`, or set its replicas to 0;
  2. export and commit `state/` to `main` (worker `gitsync sync`, run by hand before stopping, or a manual export plus commit);
  3. `gh workflow enable` the five workflows and restore their `schedule:` blocks;
  4. remove the `publish-site.yml` schedule.

## Phase 6 — The Mac screens on the website (starts once `feat/mac-dashboard` Tasks 13–15 are merged to `main`)

### Task 21: Home screen and book screens served from Postgres

**Before starting:** re-read the `feat/mac-dashboard` code as merged. Its names may have changed since 2026-11-14. Adapt the names below to it; don't adapt it to them.

**Files:**
- Modify:
  - `dashboard/book_inputs.py`: the champions read (on the Mac branch, `open(os.path.join(fxb.STATE_DIR, f"champions_{account}.json"))`) becomes `storage.read_doc(...)`.
  - `home/seen.py` is not used under `--site`. Pass the home builder a no-op "seen" so nothing is marked as new (design 5.4).
  - `dashboard/__main__.py`: add `--site`.
  - `dashboard/server.py`: under `--site`, `/` serves `home.html` and `/classic` serves the terminal `index.html`.
  - `deploy/start-web.sh`: add `--site`.
- Test: `tests/test_site_screens.py`

**Interfaces:**
- `--site` wires the server's `home=` builder to `dashboard.home.build_home`. Its `jobs=` argument comes from `worker.history.job_health(pg_store.shared(), now)`, mapped to the dict shape `trading_algo/home/jobs.py` produces. The GitHub sync step is skipped.
- `books=` is wired to the merged `book_service`.

- [ ] **Step 1: Write the failing tests:**
  - `test_site_landing_is_the_home_screen` (`/` returns the `home.html` markup);
  - `test_classic_view_is_reachable` (`/classic` returns the terminal `index.html`);
  - `test_home_reads_job_health_from_job_runs` (seed one `missed` job; `/api/home` shows it as missed);
  - `test_site_writes_no_seen_file` (Postgres mode; no file written; findings are not marked new);
  - `test_sync_query_is_ignored_on_the_site` (`/api/home?sync=1` triggers no GitHub sync);
  - `test_book_inputs_reads_champions_from_postgres`.
- [ ] **Step 2: Run them.** `pytest tests/test_site_screens.py -v` → FAIL.
- [ ] **Step 3: Implement** the wiring.
- [ ] **Step 4: Run the tests.** `pytest tests/test_site_screens.py -v` → PASS. `pytest -q` → no regressions. Run `docker build` plus the `/healthz` check from Task 16 again.
- [ ] **Step 5: Commit, then deploy with Matt's go.** Commit with `git commit -m "feat(site): the Midnight home and book screens on the website, read from Postgres"`. Then, with Matt's go, push. Railway redeploys `web` from `main`. Matt opens the site and checks it.

---

## Spec coverage (self-check)

| Spec item | Task |
|---|---|
| G1 on time; 5.3 schedule, catch-up, one leader, no overlap | 7, 8, 9, 10, 12, 19 |
| G2 / 5.2 Postgres one store; ownership; advisory locks; adding accounts later | 1–6 (the schema keys books by `store, account`; a `users` table plus an owner column is additive) |
| G3 / 5.4 public visitor pages, `--public`, read-only, shared price cache, no secrets, `/healthz`, home from `job_runs` | 13, 14, 21 |
| G3 / 5.4 Matt's login and the Runs page; logs cleaned of secrets | 12, 15, 9 |
| G4 no strategy change; models cleared; known on-time difference | 8 (exact commands), 3 (regression gate), 19 step 3 |
| G5 / 5.5 backups, nightly export incl. `.db`, way back | 18 step 2, 11, 6, 19 step 4, 20 |
| G6 run history and alerts | 9, 12, 15, 19 |
| 5.1 layout, region, private DB, image, `tzdata`, no `state/` in image | 16, 18 |
| 5.6 workflows retired; tests and research stay; public site daily; backtest cache imported | 20, 17, 11 (git-owned import) |
| 5.7 backup first, conversion tested, trial, switch, way back | 6, 18, 19, 20 |
| 5.8 Mac app untouched | none on purpose (Task 21 touches only the website's use of the shared code) |
| AC1 | every task's "pytest -q" + regression gate (Task 3) |
| AC2 | 1, 2 (both backends, CI Postgres) |
| AC3 | 6 |
| AC4 | 3, 16 |
| AC5 | 7, 8 |
| AC6 | 13, 15 |
| AC7 | 14 |
| AC8 | 9, 10 |
| AC9 | 19 |
| AC10 | 20 step 9 |
