#!/usr/bin/env bash
# Run tools/storage_capture_bytea_boundary_test.sql against a throwaway LOCAL PostgreSQL.
#
# It never contacts Supabase and never reads credentials. The SQL ends in ROLLBACK, so the
# cluster is left unchanged; this script creates its own cluster under a scratch directory when
# one is not already supplied.
#
#   tools/storage_capture_bytea_boundary_test.sh                 # start a throwaway cluster
#   PGHOST=/path/to/socket tools/storage_capture_bytea_boundary_test.sh   # reuse one
#
# Requires a local postgresql server package (initdb/pg_ctl/psql). PostgreSQL refuses to run as
# root, so when started here it runs as the local `postgres` account.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
sql="$here/storage_capture_bytea_boundary_test.sql"
bin="${PGBIN:-$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | tail -1)}"
owned=0

if [ -z "${PGHOST:-}" ]; then
  scratch="${PGSCRATCH:-${TMPDIR:-/tmp}/mr-bytea-boundary-pg}"
  rm -rf "$scratch"; mkdir -p "$scratch/run"
  if [ "$(id -u)" = "0" ]; then
    chown -R postgres:postgres "$scratch"
    as_pg() { su postgres -c "$1"; }
  else
    as_pg() { bash -c "$1"; }
  fi
  as_pg "$bin/initdb -D $scratch/data -U mr --auth=trust" >/dev/null
  as_pg "$bin/pg_ctl -D $scratch/data -o \"-k $scratch/run -c listen_addresses=''\" -l $scratch/log start" >/dev/null
  export PGHOST="$scratch/run"
  owned=1
  trap 'as_pg "$bin/pg_ctl -D $scratch/data stop" >/dev/null 2>&1 || true' EXIT
fi

export PGUSER="${PGUSER:-mr}" PGDATABASE="${PGDATABASE:-postgres}"
"$bin/psql" -v ON_ERROR_STOP=1 -X -q -f "$sql"
echo "capture bytea boundary: completed against $("$bin/psql" -tAc 'show server_version')${owned:+ (throwaway cluster)}"
