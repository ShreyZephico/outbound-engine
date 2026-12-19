#!/usr/bin/env bash
# Shared helpers for the server scripts. Sourced, not run.
APP_DIR="${APP_DIR:-/opt/outbound}"
COMPOSE=(docker compose -f "$APP_DIR/docker-compose.prod.yml")

load_ops_env() {
  if [ -f "$APP_DIR/ops.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$APP_DIR/ops.env"
    set +a
  fi
}

slack() {  # slack "message": never fails the caller
  local msg="$1"
  [ -n "${SLACK_WEBHOOK_URL:-}" ] || { echo "(no SLACK_WEBHOOK_URL) $msg"; return 0; }
  local body
  body=$(printf '%s' "$msg" | python3 -c 'import json,sys; print(json.dumps({"text": sys.stdin.read()}))')
  curl -s -m 10 -X POST -H 'Content-Type: application/json' --data "$body" "$SLACK_WEBHOOK_URL" >/dev/null || true
}

current_tag() {  # the engine image tag in the compose file, e.g. v1
  grep -E '^\s*image:\s*outbound-engine:' "$APP_DIR/docker-compose.prod.yml" | head -1 | sed -E 's/.*outbound-engine:([^ #]+).*/\1/'
}

set_tag() {
  sed -i -E "s#(^\s*image:\s*outbound-engine:)[^ #]+#\1$1#" "$APP_DIR/docker-compose.prod.yml"
}

wait_healthy() {  # wait_healthy seconds
  local end=$((SECONDS + ${1:-60}))
  while [ $SECONDS -lt $end ]; do
    if curl -fsS -m 5 http://127.0.0.1:8000/health >/dev/null 2>&1; then return 0; fi
    sleep 3
  done
  return 1
}
