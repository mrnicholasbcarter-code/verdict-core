#!/usr/bin/env bash
# Bake a Claude Code login into a local image. Never push that image.
#   auth.sh start    boot a container to sign in to
#   auth.sh commit   verify the login, save the image, remove the container
set -euo pipefail
source "$(dirname "$0")/common.sh"
AUTH=verdict-orca-auth-login
case "${1:-}" in
  start)
    docker run -d --name "$AUTH" --entrypoint sleep "$BASE_IMAGE" infinity >/dev/null
    log "Sign in, then run 'claude' once to finish first-run prompts:"
    log "  docker exec -it -u orca -e HOME=/home/orca -w /home/orca $AUTH bash -c 'claude auth login && claude'"
    log "Then: scripts/orca-vm/auth.sh commit"
    ;;
  commit)
    docker exec -u orca -e HOME=/home/orca "$AUTH" claude auth status >/dev/null ||
      die "Claude Code is not signed in inside $AUTH; not saving the image"
    docker commit --change 'ENTRYPOINT ["/usr/local/bin/orca-entrypoint"]' --change 'CMD []' \
      "$AUTH" "$IMAGE" >/dev/null
    docker rm -f "$AUTH" >/dev/null
    log "Saved $IMAGE"
    ;;
  *) die "usage: auth.sh start|commit" ;;
esac
