#!/usr/bin/env bash
# Go back to an older image, optionally restoring a backup too:
#   ./deploy/rollback.sh v1
#   ./deploy/rollback.sh v1 backups/outbound-2026-12-20-0300.db.gz
# Restoring stops the engine and Litestream, swaps the database (dropping stale -wal/-shm files), then starts again.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=deploy/lib.sh
. "$here/lib.sh"
load_ops_env

tag="${1:?usage: rollback.sh <tag> [backup-file.db.gz]}"
backup="${2:-}"
docker image inspect "outbound-engine:$tag" >/dev/null || { echo "image outbound-engine:$tag is not loaded"; exit 1; }

set_tag "$tag"
if [ -n "$backup" ]; then
  [ -f "$backup" ] || { echo "no such file: $backup"; exit 1; }
  name="$(basename "$backup")"
  case "$(cd "$(dirname "$backup")" && pwd)" in
    "$APP_DIR/backups") ;;
    *) echo "put the backup in $APP_DIR/backups first"; exit 1 ;;
  esac
  echo "stopping engine + litestream"
  "${COMPOSE[@]}" stop engine litestream
  echo "restoring $name (as the container user, keeping the current DB as outbound.db.before-restore)"
  docker run --rm --user 10001:10001 -v "$APP_DIR/data:/data" -v "$APP_DIR/backups:/backups:ro" \
    --entrypoint sh "outbound-engine:$tag" -c "
      set -e
      gunzip -c '/backups/$name' > /data/outbound.db.restore
      python -c \"import sqlite3,sys; r=sqlite3.connect('/data/outbound.db.restore').execute('PRAGMA integrity_check').fetchone()[0]; sys.exit(0 if r=='ok' else 'integrity_check: '+r)\"
      [ -f /data/outbound.db ] && mv /data/outbound.db /data/outbound.db.before-restore
      rm -f /data/outbound.db-wal /data/outbound.db-shm
      mv /data/outbound.db.restore /data/outbound.db"
fi
"${COMPOSE[@]}" up -d
if wait_healthy 60; then
  slack ":leftwards_arrow_with_hook: Outbound Engine rolled back to $tag${backup:+ with database $(basename "$backup")} on $(hostname)."
  echo "healthy on $tag"
else
  slack ":rotating_light: Rollback to $tag on $(hostname) is unhealthy. Check the logs."
  exit 1
fi
