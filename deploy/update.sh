#!/usr/bin/env bash
# Deploy a new engine image with automatic rollback:
#   ./deploy/update.sh v2 outbound-engine-v2.tar.gz
# backup -> docker load -> switch tag -> up -d -> wait for /health (60 s) -> roll back + alert if unhealthy.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=deploy/lib.sh
. "$here/lib.sh"
load_ops_env

new_tag="${1:?usage: update.sh <new-tag> <image-tarball>}"
tarball="${2:?usage: update.sh <new-tag> <image-tarball>}"
[ -f "$tarball" ] || { echo "no such file: $tarball"; exit 1; }

old_tag="$(current_tag)"
echo "current: outbound-engine:$old_tag  ->  new: outbound-engine:$new_tag"

echo "1/4 backup before the update"
"$here/backup.sh"

echo "2/4 load the image"
docker load -i "$tarball"
docker image inspect "outbound-engine:$new_tag" >/dev/null

echo "3/4 switch and start (compose stops the old container first: never two at once)"
set_tag "$new_tag"
"${COMPOSE[@]}" up -d engine

echo "4/4 wait for /health"
if wait_healthy 60; then
  echo "healthy on $new_tag"
  slack ":rocket: Outbound Engine updated to $new_tag on $(hostname)."
  exit 0
fi

echo "UNHEALTHY: rolling back to $old_tag"
"${COMPOSE[@]}" logs --tail 50 engine || true
set_tag "$old_tag"
"${COMPOSE[@]}" up -d engine
if wait_healthy 60; then
  slack ":warning: Update to $new_tag failed its health check on $(hostname); rolled back to $old_tag (healthy). If $new_tag changed the database, restore the pre-update backup with rollback.sh."
else
  slack ":rotating_light: Update to $new_tag failed AND rollback to $old_tag is unhealthy on $(hostname). Act now."
fi
exit 1
