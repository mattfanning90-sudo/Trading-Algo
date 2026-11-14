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
# Only the superuser is trusted over TCP; every other login must present its
# password (scram), so tests can prove a role's password really is checked.
cat > "$DATA/pg_hba.conf" <<'HBA'
local   all  all                    trust
host    all  postgres  127.0.0.1/32 trust
host    all  postgres  ::1/128      trust
host    all  all       127.0.0.1/32 scram-sha-256
host    all  all       ::1/128      scram-sha-256
HBA
"$PGBIN/pg_ctl" -D "$DATA" reload >&2
echo "export TEST_DATABASE_URL=postgresql://postgres@localhost:$PORT/postgres"
