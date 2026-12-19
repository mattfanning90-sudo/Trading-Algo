// Railway project file (Infrastructure as Code).
// Docs: https://docs.railway.com/infrastructure-as-code
//       https://docs.railway.com/infrastructure-as-code/reference
// Replaces railway.json / railway.toml (Config as Code, deprecated):
//       https://docs.railway.com/deploy/config-as-code
// Needs the SDK installed locally: `npm install` (package.json pins railway 3.20.3).
//
// Secrets are never written here: preserve() keeps the value set in Railway.
//
// Found 2026-12-06 while provisioning (deploy/README.md):
//   - This file DOES manage restart policy, draining time and watch paths even
//     though the docs don't show them: an undeclared value is reset on apply. The
//     SDK's types (IntentServiceConfig: build / deploy / regions) express them, so
//     they are declared below and the file is the single record.
//   - Watch paths NEVER include state/: the nightly state commit must not
//     redeploy (and so restart) the worker.
//   - Postgres has no TCP proxy (no public address); verified with
//     `railway tcp-proxy list --service postgres`.
//   - Web DATABASE_URL is preserve(): it is the read-only role's (web_ro) URL,
//     composed in Railway from worker.WEB_DB_PASSWORD and the postgres host, port
//     and database references. The exact template is in deploy/README.md.
//   - Worker WORKER_MODE, GITHUB_DEPLOY_KEY_SECRET and ALERT_WEBHOOK_URL are Railway-owned
//     (preserve()): WORKER_MODE=trial during the trial; the other two are set only
//     at the switch, when the worker is meant to commit state / send alerts.
//   - Scheduled volume backups need a Railway Pro workspace (refused on 2026-12-06).
import { defineRailway, postgres, preserve, project, service } from "railway/iac";

const WATCH = ["trading_algo/**", "deploy/**", ".railway/**", "Dockerfile", "requirements.txt"];

export default defineRailway(() => {
  const db = postgres("postgres");

  // Railway's start command REPLACES the image ENTRYPOINT (verified 2026-12-06:
  // /proc/1/comm was "python"), so tini is named here to stay PID 1 — it reaps
  // the step processes the worker kills and forwards SIGTERM on redeploys.
  const web = service("web", {
    start: "tini -- sh deploy/start-web.sh",
    healthcheck: "/healthz",
    build: { watchPatterns: WATCH },  // Railway builds the Dockerfile automatically
    deploy: { restartPolicyType: "ON_FAILURE" },
    regions: { "us-west2": 1 },
    env: {
      DATABASE_URL: preserve(),
      SESSION_SECRET: preserve(),
      SITE_PASSWORD: preserve(),
      TIINGO_API_SECRET: preserve(),
    },
  });

  const worker = service("worker", {
    start: "tini -- python -m trading_algo.worker",
    build: { watchPatterns: WATCH },  // Railway builds the Dockerfile automatically
    // ALWAYS: the worker must come back after any exit (it exits on purpose when
    // it loses the leader lock). 1800 s: the longest a job step may run, so a
    // redeploy lets the current job finish (it stops between jobs on SIGTERM).
    deploy: { restartPolicyType: "ALWAYS", drainingSeconds: 1800 },
    regions: { "us-west2": 1 },
    env: {
      DATABASE_URL: db.env.DATABASE_URL,
      WORKER_MODE: preserve(),
      GITHUB_TOKEN: preserve(),
      GITHUB_DEPLOY_KEY_SECRET: preserve(),
      ALERT_WEBHOOK_URL: preserve(),
      WEB_DB_PASSWORD: preserve(),
      TIINGO_API_SECRET: preserve(),
    },
  });

  return project("trading-algo", { resources: [web, worker, db] });
});
