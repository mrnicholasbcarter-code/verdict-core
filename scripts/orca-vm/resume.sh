#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
name="$(payload_resource)"
docker start "$name" >/dev/null
# Docker may assign a new port, and the token tmpfs is empty after a stop.
connect_ssh "$name"
inject_git_auth "$name"
emit_result "$name"
