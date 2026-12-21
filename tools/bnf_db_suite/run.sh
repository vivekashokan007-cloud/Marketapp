#!/usr/bin/env bash
# Owner-scoped bnf_paper_events migration against a THROWAWAY PostgreSQL cluster (never production, no network).
#   tools/bnf_db_suite/run.sh            (needs postgresql-16 server binaries; runs as the `postgres` OS user when root)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
BIN="${PG_BIN:-/usr/lib/postgresql/16/bin}"
WORK="$(mktemp -d /tmp/bnf_db_suite.XXXXXX)"
SOCK="$WORK/sock"; DATA="$WORK/data"; mkdir -p "$SOCK"
RUN=(); if [[ "$(id -u)" == "0" ]]; then chown -R postgres "$WORK"; chmod 755 "$WORK"; RUN=(runuser -u postgres --); fi
trap '"${RUN[@]}" "$BIN/pg_ctl" -D "$DATA" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT
"${RUN[@]}" "$BIN/initdb" -D "$DATA" -A trust -U postgres >/dev/null
"${RUN[@]}" "$BIN/pg_ctl" -D "$DATA" -o "-c listen_addresses='' -c unix_socket_directories='$SOCK'" -l "$WORK/log" -w start >/dev/null
export PGHOST="$SOCK" PGUSER=postgres
if [[ -n "${ONLY:-}" ]]; then python3 "tools/bnf_db_suite/${ONLY}.py"; exit $?; fi
python3 tools/bnf_db_suite/suite.py
# Optional: a REAL PostgREST + JWT run (POSTGREST_BIN=/path/to/postgrest; v12 tested)
python3 tools/bnf_db_suite/rest_suite.py
python3 tools/bnf_db_suite/lifecycle_suite.py
python3 tools/bnf_db_suite/atomic_suite.py
python3 tools/bnf_db_suite/review/reconciliation_suite.py
python3 tools/bnf_db_suite/restore_suite.py
python3 tools/bnf_db_suite/app_config_suite.py
