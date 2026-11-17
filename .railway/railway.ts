// Railway project file (Infrastructure as Code).
// Docs: https://docs.railway.com/infrastructure-as-code
//       https://docs.railway.com/infrastructure-as-code/reference
// Replaces railway.json / railway.toml (Config as Code, deprecated; not read
// after 2026-12-01): https://docs.railway.com/deploy/config-as-code
//
// Secrets are never written here: preserve() keeps the value set in Railway.
//
// NOT expressible in this file per the docs read 2026-11-17 (Task 18 must set
// these in the dashboard, then record them in deploy/README.md):
//   - Restart policy: web = ON_FAILURE, worker = ALWAYS
//   - Watch paths (both services): trading_algo/**, deploy/**, .railway/**,
//     Dockerfile, requirements.txt. NEVER state/ (the nightly state commit
//     must not redeploy, and so restart, the worker)
//   - Postgres TCP proxy: OFF
//   - Web DATABASE_URL: the docs show no way to compose a reference string, so
//     it is preserve(). Set it to the read-only role:
//     user web_ro, password = the worker's WEB_DB_PASSWORD, private host/port/db of Postgres
//   - Worker WORKER_MODE, GITHUB_TOKEN and ALERT_WEBHOOK_URL are dashboard-owned,
//     so they are preserve(): Task 18 sets WORKER_MODE=trial in the dashboard
//     (preserve() never overwrites it from this file), and sets the other two
//     only when the worker is meant to commit state / send alerts
import { defineRailway, postgres, preserve, project, service } from "railway/iac";

export default defineRailway(() => {
  const db = postgres("postgres");

  const web = service("web", {
    start: "sh deploy/start-web.sh",
    healthcheck: "/healthz",
    env: {
      DATABASE_URL: preserve(),
      SESSION_SECRET: preserve(),
      SITE_PASSWORD: preserve(),
      TIINGO_API_SECRET: preserve(),
    },
  });

  const worker = service("worker", {
    start: "python -m trading_algo.worker",
    env: {
      DATABASE_URL: db.env.DATABASE_URL,
      WORKER_MODE: preserve(),
      GITHUB_TOKEN: preserve(),
      ALERT_WEBHOOK_URL: preserve(),
      WEB_DB_PASSWORD: preserve(),
      TIINGO_API_SECRET: preserve(),
    },
  });

  return project("trading-algo", { resources: [web, worker, db] });
});
