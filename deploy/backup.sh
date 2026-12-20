#!/usr/bin/env bash
# Nightly backup: consistent SQLite copy (online backup API, not cp) -> integrity_check -> gzip ->
# keep 14 days locally -> copy off-site with rclone. Slack alert on any failure. Cron runs it at 03:00 IST.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=deploy/lib.sh
. "$here/lib.sh"
load_ops_env

trap 'slack ":rotating_light: Outbound backup FAILED on $(hostname) at line $LINENO. Check $APP_DIR/logs/backup.log"' ERR

# runs inside the engine container as its own user, so file permissions always match
out=$(docker exec outbound-engine outbound backup --dest /app/backups --keep-days 14)
echo "$(date '+%F %T') local backup: $APP_DIR/backups/$(basename "$out")"

if [ -n "${RCLONE_REMOTE:-}" ]; then
  # a pinned, current rclone from its official image: Ubuntu's packaged rclone (1.60) gets
  # "501 Not Implemented" from Cloudflare R2 on the first try. Uses the deploy user's rclone.conf.
  docker run --rm -v "$HOME/.config/rclone:/config/rclone:ro" -v "$APP_DIR/backups:/backups:ro" \
    "rclone/rclone:${RCLONE_IMAGE_TAG:-1.76.1}" copy /backups "$RCLONE_REMOTE" --include '*.db.gz' --max-age 25h
  echo "$(date '+%F %T') off-site copy: $RCLONE_REMOTE"
else
  echo "RCLONE_REMOTE not set in ops.env: off-site copy skipped" >&2
  slack ":warning: Outbound backup on $(hostname): local copy OK, but RCLONE_REMOTE is not set, so there is no off-site copy."
fi
