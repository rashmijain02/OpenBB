#!/usr/bin/env bash
# PDP rebuild verifier live test (#1649, SC-017): published synthetic generations
# rebuild from retained evidence and match their receipts; a tampered fact, a
# mirror batch past retention and an erased generation are reported as such.
# Starts a THROWAWAY mysql:8.4 (--rm) on a free 127.0.0.1 port (random in
# 20000-59999, never 3306; PDP_LIVE_PORT overrides), runs
# tests/portfolio_db/test_rebuild_verifier_live.py (synthetic data only, no
# SnapTrade/brokerage call), then stops the container (only if this script
# started it) and deletes the password file. Never touches port 3306. Needs
# docker, bash and a python with pytest. Exports the test isolation variables
# itself (temp HOME, dead DB_*/MYSQL_*).
# Usage: scripts/pdp_rebuild_verifier_live.sh [python-executable]
set -euo pipefail
PY="${1:-python}"
# The script cd's later: resolve the interpreter to an absolute path first.
if [ "${PY#/}" = "$PY" ] && [ "${PY#?:}" = "$PY" ]; then
  PY="$(command -v "$PY" || true)"
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  echo "python interpreter not found or not executable; pass an absolute path" >&2
  exit 2
fi
# A free loopback port: random, checked free, never 3306 (PDP_LIVE_PORT overrides).
PORT="${PDP_LIVE_PORT:-$("$PY" -c '
import random, socket
for _ in range(50):
    p = random.randint(20000, 59999)
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", p))
        except OSError:
            continue
    print(p)
    break
' | tr -d '\r')}"
if [ -z "$PORT" ] || [ "$PORT" = 3306 ]; then
  echo "no free loopback port found" >&2
  exit 2
fi
NAME="pdp-rebuild-verifier-$$"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
PWFILE="$WORK/root.pw"
STARTED=0
cleanup() {
  if [ "$STARTED" = 1 ]; then
    docker stop "$NAME" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
umask 077
export HOME="$WORK" USERPROFILE="$WORK"
export DB_HOST=127.0.0.1 DB_PORT=1 DB_USER=nobody DB_PASSWORD=x DB_NAME=nonexistent
export MYSQL_HOST=127.0.0.1 MYSQL_PORT=1 MYSQL_USER=nobody MYSQL_PASSWORD=x
export MYSQL_DATABASE=nonexistent
if command -v cygpath >/dev/null 2>&1; then USERPROFILE="$(cygpath -w "$WORK")"; fi
"$PY" -c "import secrets; print(secrets.token_hex(16))" > "$PWFILE"
PW="$(cat "$PWFILE")"
docker run -d --rm --name "$NAME" -p "127.0.0.1:${PORT}:3306" \
  -e MYSQL_ROOT_PASSWORD="$PW" mysql:8.4 >/dev/null
STARTED=1
echo "waiting for the throwaway server on 127.0.0.1:${PORT} ..."
ready=0
for _ in $(seq 1 90); do
  if docker exec "$NAME" mysqladmin ping -uroot -p"$PW" --silent >/dev/null 2>&1; then
    ready=1; break
  fi
  sleep 2
done
[ "$ready" = 1 ] || { echo "server did not become ready" >&2; exit 1; }
sleep 5  # the entrypoint restarts mysqld once after init
cd "$ROOT/openbb_platform/tools/portfolio_utils"
PDP_DDL_SMOKE_DSN="mysql://root:${PW}@127.0.0.1:${PORT}" \
  "$PY" -m pytest -m integration -p no:cacheprovider \
  tests/portfolio_db/test_rebuild_verifier_live.py -v
