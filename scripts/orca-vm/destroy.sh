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
if [ -n "$port" ] && [ -n "$host_key" ] && [ -f "$KNOWN_HOSTS" ] &&
  ssh-keygen -F "[127.0.0.1]:$port" -f "$KNOWN_HOSTS" 2>/dev/null | grep -qF "$host_key"; then
  ssh-keygen -R "[127.0.0.1]:$port" -f "$KNOWN_HOSTS" >/dev/null 2>&1
fi
log "Removed $name"
