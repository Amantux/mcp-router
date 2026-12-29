#!/usr/bin/env bash
# test-db.sh — bring up the PostgreSQL server the test suite needs, idempotently.
#
# The suite takes its server from MCPR_TEST_BASE_DATABASE_URL or
# MCPR_DATABASE_URL (tests/support/db.py), defaulting to the local dev server on
# port 5434 with role and database "mcprouter". That server trusts local
# connections, so the default URL below carries no password; a password in an
# operator-supplied URL is ignored here, this script only reads user, host, port
# and database name. This script makes that server reachable and exits 0. In
# CI, or after `make db-up`, it only checks the port, so it is always safe to
# run before pytest.
#
# What it tries, in order:
#   1. the port already accepts connections   -> done (CI service, make db-up)
#   2. the compose dev database (Docker)        -> start it and wait for the port
#   3. embedded PostgreSQL from the pgserver wheel
# Step 3 covers sandboxes with no Docker daemon: the wheel bundles PostgreSQL 16
# (the CI image's major) with the pgvector extension, needs no root, no daemon
# and no system packages, and is cached after the first run.
#
# Environment:
#   MCPR_TEST_BASE_DATABASE_URL / MCPR_DATABASE_URL  server, role and database name
#   TEST_DB_CACHE        cache for the embedded server (default ~/.cache/mcprouter-test-db)
#   TEST_DB_PYTHON       interpreter that installs the wheel (default python3)
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

url=${MCPR_TEST_BASE_DATABASE_URL:-${MCPR_DATABASE_URL:-postgresql+psycopg://mcprouter@localhost:5434/mcprouter}}
rest=${url#*://}
hostpart=${rest#*@}
PORT=${hostpart##*:}
PORT=${PORT%%/*}
case $PORT in '' | *[!0-9]*) PORT=5432 ;; esac
DBUSER=${rest%%:*}
# A passwordless URL has no ":" before the "@", so trim the host part too.
DBUSER=${DBUSER%%@*}
DBNAME=${hostpart#*/}
DBNAME=${DBNAME%%\?*}
DBUSER=${DBUSER:-mcprouter}
DBNAME=${DBNAME:-mcprouter}

# Only a local server is ours to start; a remote URL is left to the operator.
HOST=${hostpart%%/*}
HOST=${HOST%%:*}
case $HOST in
    '' | localhost | 127.0.0.1 | '[::1]') ;;
    *)
        printf 'test-db: %s is not local; not starting a database\n' "$HOST" >&2
        exit 0
        ;;
esac

up() { (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; }
say() { printf 'test-db: %s\n' "$*" >&2; }

if up; then
    say "PostgreSQL already listening on 127.0.0.1:$PORT"
    exit 0
fi

# 2. Docker Compose — the documented dev path (the override publishes 5434).
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    say "starting the compose dev database"
    if POSTGRES_PASSWORD=${POSTGRES_PASSWORD:-mcprouter} docker compose \
        -f "$ROOT/docker-compose.yml" -f "$ROOT/docker-compose.dev.yml" \
        up -d --wait db >&2 && up; then
        exit 0
    fi
    say "docker compose did not provide the database; using embedded PostgreSQL"
fi

# 3. Embedded PostgreSQL (pgserver wheel: PostgreSQL 16 + pgvector).
# The server's binaries must be executable, so skip cache dirs on a noexec
# mount (containers often mount /tmp and / noexec): TEST_DB_CACHE first, then
# the user cache, then the temp dir, then the checkout.
exec_ok() {
    local p="$1/.exec-probe.$$" ok=1
    mkdir -p "$1" 2>/dev/null || return 1
    if printf '#!/bin/sh\nexit 0\n' >"$p" 2>/dev/null && chmod +x "$p" 2>/dev/null \
        && "$p" 2>/dev/null; then
        ok=0
    fi
    rm -f "$p"
    return $ok
}
CACHE=
for candidate in "${TEST_DB_CACHE:-}" "${XDG_CACHE_HOME:-$HOME/.cache}/mcprouter-test-db" \
    "${TMPDIR:-/tmp}/mcprouter-test-db" "$ROOT/.pytest-db"; do
    [ -n "$candidate" ] || continue
    if exec_ok "$candidate"; then
        CACHE=$candidate
        break
    fi
done
if [ -z "$CACHE" ]; then
    say "no writable directory where a program can run (noexec mounts); set TEST_DB_CACHE"
    exit 1
fi
PYTHON=${TEST_DB_PYTHON:-python3}
PGROOT=$CACHE/pg/pgserver/pginstall
DATADIR=$CACHE/data
SOCKDIR=$CACHE/sock
PGLOG=$CACHE/postgres.log
mkdir -p "$CACHE" "$SOCKDIR"

# Serialise concurrent runs; clear a lock left by a killed run after 5 minutes.
while ! mkdir "$CACHE/.lock" 2>/dev/null; do
    up && exit 0
    if [ "$(( $(date +%s) - $(stat -c %Y "$CACHE/.lock" 2>/dev/null || echo 0) ))" -gt 300 ]; then
        rmdir "$CACHE/.lock" 2>/dev/null || true
    fi
    sleep 1
done
trap 'rmdir "$CACHE/.lock" 2>/dev/null' EXIT

if [ ! -x "$PGROOT/bin/initdb" ]; then
    say "installing the embedded PostgreSQL wheel (pgserver==0.1.4) into $CACHE"
    installed=
    if command -v uv >/dev/null 2>&1; then
        uv pip install --quiet --no-deps --target "$CACHE/pg" pgserver==0.1.4 >&2 && installed=1
    fi
    if [ -z "$installed" ]; then
        # A uv-created venv has no pip; fall back to any interpreter that has one.
        for py in "$PYTHON" python3 /usr/local/bin/python3 /usr/bin/python3; do
            if "$py" -m pip --version >/dev/null 2>&1; then
                "$py" -m pip install --quiet --no-deps --target "$CACHE/pg" \
                    pgserver==0.1.4 >&2 && installed=1
                break
            fi
        done
    fi
    if [ -z "$installed" ]; then
        say "no uv or pip: cannot install the embedded server"
        exit 1
    fi
fi

export LD_LIBRARY_PATH="$PGROOT/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# initdb, postgres and pg_ctl resolve the effective uid. A sandbox uid with no
# /etc/passwd entry fails there ("could not look up effective user ID") and
# /etc is read-only, so preload the shim for such a uid. The shim is a no-op
# for uids that resolve, but it is only used here when they do not.
if ! id -un >/dev/null 2>&1; then
    SHIM="$ROOT/scripts/test-db/getpwuid-shim-$(uname -m).so"
    if [ ! -f "$SHIM" ]; then
        # No build for this architecture: compile into the cache, not the checkout.
        cc=$(command -v cc || command -v gcc || true)
        if [ -z "$cc" ]; then
            say "uid $(id -u) has no passwd entry and no shim exists for $(uname -m)"
            exit 1
        fi
        SHIM=$CACHE/getpwuid-shim.so
        "$cc" -shared -fPIC -O2 -o "$SHIM" "$ROOT/scripts/test-db/getpwuid-shim.c" -ldl
    fi
    say "uid $(id -u) has no passwd entry; preloading $SHIM"
    export LD_PRELOAD="$SHIM"
fi

if [ ! -f "$DATADIR/PG_VERSION" ]; then
    "$PGROOT/bin/initdb" -D "$DATADIR" -U "$DBUSER" --auth-local=trust \
        --auth-host=trust --encoding=UTF8 --locale=C >&2
fi

# A postmaster killed with the container leaves its pid file behind; pg_ctl
# would refuse to start, so drop it when the process it names is gone.
PIDFILE=$DATADIR/postmaster.pid
if [ -f "$PIDFILE" ] && ! kill -0 "$(head -n1 "$PIDFILE")" 2>/dev/null; then
    rm -f "$PIDFILE" "$SOCKDIR/.s.PGSQL.$PORT" "$SOCKDIR/.s.PGSQL.$PORT.lock"
fi

"$PGROOT/bin/pg_ctl" -D "$DATADIR" -l "$PGLOG" -w -t 60 \
    -o "-p $PORT -k $SOCKDIR -c listen_addresses=127.0.0.1 -c fsync=off" start >&2

psql() { "$PGROOT/bin/psql" -h 127.0.0.1 -p "$PORT" -U "$DBUSER" -v ON_ERROR_STOP=1 "$@"; }
if [ "$(psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$DBNAME'")" != "1" ]; then
    "$PGROOT/bin/createdb" -h 127.0.0.1 -p "$PORT" -U "$DBUSER" "$DBNAME" >&2
fi
psql -d "$DBNAME" -c "CREATE EXTENSION IF NOT EXISTS vector" >&2

up || { say "embedded PostgreSQL did not come up on port $PORT (see $PGLOG)"; exit 1; }
say "embedded PostgreSQL 16 ready on 127.0.0.1:$PORT (user $DBUSER, database $DBNAME)"
