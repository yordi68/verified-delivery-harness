#!/usr/bin/env bash
# Run the harness locally and drive the local Sim Hours contract check against it.
# Usage: scripts/local_check.sh [extra contract_check args...]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

SECRET="${SIMHOURS_REGISTRATION_SECRET:-whsec_Zm9yZ2UtbG9jYWwtY29udHJhY3QtY2hlY2sta2V5LTAx}"
PORT="${HARNESS_PORT:-8123}"
WORKDIR="${SIMHOURS_WORKDIR:-$(mktemp -d "${TMPDIR:-/tmp}/forge-local-check.XXXXXX")}"

GATEWAY_PORT="$(uv run python - <<'PY'
import socket
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
PY
)"
GATEWAY_STATE="$WORKDIR/fake-gateway-state.json"

export SIMHOURS_REGISTRATION_SECRET="$SECRET"
export SIMHOURS_WORKDIR="$WORKDIR"
export HOST=127.0.0.1
export PORT
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export SIMHOURS_MODEL_OPENAI_BASE_URL="http://127.0.0.1:$GATEWAY_PORT/v1"
export SIMHOURS_MODEL_API_KEY="fake-local-check-key"
export SIMHOURS_MODEL_NAME="fake-model"
export SIMHOURS_BUDGET_USD="2.0"

mkdir -p "$WORKDIR"

uv run python -m harness.sim.fake_model_gateway --host 127.0.0.1 --port "$GATEWAY_PORT" --state-file "$GATEWAY_STATE" --api-key "$SIMHOURS_MODEL_API_KEY" --model "$SIMHOURS_MODEL_NAME" >"$WORKDIR/gateway.log" 2>&1 &
GATEWAY_PID=$!
uv run python -m harness.main --host 127.0.0.1 --port "$PORT" >"$WORKDIR/server.log" 2>&1 &
SERVER_PID=$!
cleanup() {
  kill "$SERVER_PID" 2>/dev/null || true
  kill "$GATEWAY_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  wait "$GATEWAY_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 100); do
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && curl -fsS "http://127.0.0.1:$GATEWAY_PORT/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null
curl -fsS "http://127.0.0.1:$GATEWAY_PORT/health" >/dev/null

echo "Harness workspace: $WORKDIR" >&2
uv run python -m harness.sim.contract_check \
  --url "http://127.0.0.1:$PORT/mcp" \
  --secret "$SECRET" \
  "$@"
