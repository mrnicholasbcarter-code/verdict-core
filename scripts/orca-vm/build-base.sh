#!/usr/bin/env bash
# Build the base image (no credentials). Run by hand; rerun to refresh caches.
set -euo pipefail
source "$(dirname "$0")/common.sh"
docker build --pull -t "$BASE_IMAGE" --build-arg "REPO_URL=$REPO_URL" "$SCRIPT_DIR" >&2
log "Built $BASE_IMAGE. Next: scripts/orca-vm/auth.sh start"
