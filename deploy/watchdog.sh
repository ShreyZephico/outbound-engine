#!/usr/bin/env bash
# Every 5 minutes (cron): if /health fails twice, 30 s apart, alert Slack and restart the engine.
# /health also fails (503) when the scheduler thread has stopped working, not only when the app is down.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=deploy/lib.sh
. "$here/lib.sh"
load_ops_env

healthy() { curl -fsS -m 10 http://127.0.0.1:8000/health >/dev/null 2>&1; }

healthy && exit 0
sleep 30
healthy && exit 0

detail=$(curl -s -m 10 http://127.0.0.1:8000/health || echo "no answer")
slack ":rotating_light: Outbound Engine /health failed twice on $(hostname) ($detail). Restarting the engine."
"${COMPOSE[@]}" restart engine
if wait_healthy 90; then
  slack ":white_check_mark: Outbound Engine is healthy again after the restart."
else
  slack ":rotating_light: Outbound Engine is STILL unhealthy after a restart. Look now: docker compose -f $APP_DIR/docker-compose.prod.yml logs --tail 100 engine"
fi
