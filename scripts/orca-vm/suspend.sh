#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
name="$(payload_resource)"
docker stop "$name" >/dev/null
log "Stopped $name"
