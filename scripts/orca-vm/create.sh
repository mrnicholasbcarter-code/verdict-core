#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
name="$(container_name)"
NAME="$name"
INSTANCE="$ORCA_VM_INSTANCE_ID"
docker image inspect "$IMAGE" >/dev/null 2>&1 ||
  die "Image $IMAGE is missing. Run scripts/orca-vm/build-base.sh, then auth.sh start and commit."
if [ ! -f "$KEY" ]; then
  mkdir -p -m 700 "$(dirname "$KEY")"
  ssh-keygen -q -t ed25519 -N '' -C verdict-orca -f "$KEY" >&2
fi

if find_owned; then
  docker start "$name" >/dev/null
else
  # Clean up by the id `create` returned: only what this run made, even if a
  # concurrent create took the name or Docker can no longer be inspected.
  created=""
  trap '[ -z "$created" ] || docker rm -f "$created" >/dev/null 2>&1 || log "Could not remove $name"' EXIT
  created="$(docker create --name "$name" --label "$OWNER_LABEL=$INSTANCE" --init -p 127.0.0.1::22 \
    --tmpfs /home/orca/.config/gh:uid=1000,gid=1000,mode=0700 \
    -e "ORCA_SSH_PUBLIC_KEY=$(cat "$KEY.pub")" "$IMAGE")"
  docker start "$created" >/dev/null
fi
connect_ssh "$name"
inject_git_auth "$name"

as_orca=(docker exec -u orca -e HOME=/home/orca "$name")
# Commit identity comes from the desktop's Git config.
for field in user.name user.email; do
  value="$(git config --get "$field" || true)"
  [ -z "$value" ] || "${as_orca[@]}" git config --global "$field" "$value"
done
"${as_orca[@]}" bash -c '
  set -e
  [ -d "$1/.git" ] || git clone --branch "$3" "$2" "$1"
' _ "$PROJECT_ROOT" "$REPO_URL" "$REPO_REF" >&2
trap - EXIT
emit_result "$name"
