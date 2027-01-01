#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
name="$(payload_resource)"
if ! docker container inspect "$name" >/dev/null 2>&1; then
  log "$name is already gone"; exit 0
fi
port="$(ssh_port "$name" 2>/dev/null || true)"
host_key="$(docker exec "$name" cut -d' ' -f2 /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || true)"
docker rm -f "$name" >/dev/null
# Drop the known_hosts entry only if it is still this container's key.
[ -z "$port" ] || [ -z "$host_key" ] || forget_host "$port" "$host_key"
log "Removed $name"
