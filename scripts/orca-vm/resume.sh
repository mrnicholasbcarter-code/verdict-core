#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
load_payload
find_owned || die "$NAME does not exist"
docker start "$NAME" >/dev/null
# Docker may assign a new port, and the token tmpfs is empty after a stop.
connect_ssh "$NAME"
inject_git_auth "$NAME"
emit_result "$NAME"
