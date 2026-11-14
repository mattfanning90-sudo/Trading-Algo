#!/usr/bin/env bash
# Start (or reuse) a throwaway local Postgres for the test suite and print the
# one line to eval:  eval "$(bash scripts/pg_test_env.sh)"
# Idempotent: a second run reuses the running server. All chatter goes to stderr.
set -euo pipefail

PGBIN="${PGBIN:-/opt/homebrew/bin}"
PORT=54329
DATA="${TMPDIR:-/tmp}"
DATA="${DATA%/}/trading-algo-pg"

if [ ! -d "$DATA/base" ]; then
  "$PGBIN/initdb" -D "$DATA" -U postgres --auth=trust >&2
fi
if ! "$PGBIN/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then
  "$PGBIN/pg_ctl" -D "$DATA" -o "-p $PORT -k $DATA" -l "$DATA/server.log" -w start >&2
fi
echo "export TEST_DATABASE_URL=postgresql://postgres@localhost:$PORT/postgres"
