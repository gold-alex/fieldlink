#!/usr/bin/env bash
# End-to-end check with no Telnyx account and no hardware:
#
#   1. start the local backend (the two real function entry points on in-memory fakes)
#   2. run every simulator scenario against it            (--slow adds the ~90 s ones)
#   3. run the real device agent for a few samples
#   4. run the benchmark harness and its report on loopback
#
# This proves the code paths work together. It says nothing about cellular, and
# the benchmark numbers it prints are loopback numbers: they are thrown away.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
export INGEST_PORT="${INGEST_PORT:-18787}" API_PORT="${API_PORT:-18788}"
export INGEST_URL="http://127.0.0.1:$INGEST_PORT" FLEET_API_URL="http://127.0.0.1:$API_PORT"
export FLEET_ADMIN_TOKEN="local-dev-admin-token"
unset DEVICE_ID DEVICE_SECRET DEVICE_KID
SLOW=""
[[ "${1:-}" == "--slow" ]] && SLOW="--slow"

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
cleanup() { [[ -n "${SERVER_PID:-}" ]] && kill "$SERVER_PID" 2>/dev/null || true; rm -rf "$WORK"; }
trap cleanup EXIT

step "Starting the local backend on :$INGEST_PORT and :$API_PORT"
[[ -d "$ROOT/edge/node_modules" ]] || (cd "$ROOT/edge" && npm ci)
(cd "$ROOT/edge" && exec npx tsx local/dev-server.ts) > "$WORK/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 60); do
  curl -fsS "$INGEST_URL/health" >/dev/null 2>&1 && curl -fsS "$FLEET_API_URL/health" >/dev/null 2>&1 && break
  kill -0 "$SERVER_PID" 2>/dev/null || { cat "$WORK/server.log"; echo "backend exited"; exit 1; }
  sleep 0.5
done
curl -fsS "$INGEST_URL/health" >/dev/null || { cat "$WORK/server.log"; echo "backend did not start"; exit 1; }

step "Simulator scenarios"
"$ROOT/fieldlink" sim all --quiet $SLOW

step "Device agent, five samples"
if ! "$ROOT/fieldlink" read >/dev/null 2>&1; then
  # No readable sensor here (a CI runner, a desktop). Point the Linux driver at a
  # fixture tree so the agent's code path still runs. The values are a fixture.
  mkdir -p "$WORK/sys/class/thermal/thermal_zone0"
  echo 41250 > "$WORK/sys/class/thermal/thermal_zone0/temp"
  export FIELDLINK_SENSOR=linux_sysfs FIELDLINK_SYSFS_ROOT="$WORK/sys"
  echo "    (no real sensor on this machine: using a fixture sysfs tree)"
fi
"$ROOT/fieldlink" provision e2e-agent > "$WORK/device.env"
set -a; . "$WORK/device.env"; set +a
"$ROOT/fieldlink" run --interval 1 --count 5 --state "$WORK/agent.db" --log json > "$WORK/agent.log"
grep -c '"evt":"sent"' "$WORK/agent.log" | grep -qx 5 || { cat "$WORK/agent.log"; echo "agent did not deliver 5 readings"; exit 1; }
"$ROOT/fieldlink" diagnose e2e-agent | sed -n '1,2p'
echo "    agent delivered 5 of 5 readings"

step "Benchmark harness on loopback (numbers discarded)"
"$ROOT/fieldlink" bench run --allow-non-cellular --requests 5 --pace 0.02 --settle 0 --out "$WORK/bench" --run-id loopback > /dev/null
"$ROOT/fieldlink" bench report "$WORK/bench/loopback" > "$WORK/report.md"
grep -q "NOT-CELLULAR" "$WORK/report.md" || { echo "report did not label the run as non-cellular"; exit 1; }
[[ "$(wc -l < "$WORK/bench/loopback/requests.jsonl")" -ge 35 ]] || { echo "raw data incomplete"; exit 1; }
echo "    harness wrote raw data and a labelled report"

step "Backend log lines are structured"
# (grep -m 1, not `grep | head`: under pipefail a closed pipe would fail the script.)
grep -m 1 '"evt":"ingest"' "$WORK/server.log" | python3 -c 'import json,sys; d=json.loads(sys.stdin.readline()); assert {"device_id","status","outcome","latency_ms"} <= d.keys(), d; print("    " + json.dumps({k: d[k] for k in ("device_id","seq","status","outcome","latency_ms")}))'

printf '\n\033[1mend-to-end checks passed\033[0m\n'
