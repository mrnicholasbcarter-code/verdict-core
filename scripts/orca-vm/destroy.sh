#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
load_payload
if ! find_owned; then
  update_pins "$NAME"
  log "$NAME is already gone"; exit 0
fi
# Pins go first: if that fails, the container is still there for a retry.
update_pins "$NAME"
docker rm -f "$NAME" >/dev/null
log "Removed $NAME"
