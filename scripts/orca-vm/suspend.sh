#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
load_payload
find_owned || die "$NAME does not exist"
docker stop "$NAME" >/dev/null
log "Stopped $NAME"
