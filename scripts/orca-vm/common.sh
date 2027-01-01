# Shared by the local-docker recipe scripts. Source it; stdout stays reserved
# for the recipe result JSON.
BASE_IMAGE="${ORCA_DOCKER_BASE_IMAGE:-verdict-orca-base:latest}"
IMAGE="${ORCA_DOCKER_IMAGE:-verdict-orca-auth:latest}"
REPO_URL="${ORCA_DOCKER_REPO_URL:-https://github.com/mrnicholasbcarter-code/verdict-core.git}"
REPO_REF="${ORCA_DOCKER_REPO_REF:-main}"
PROJECT_ROOT=/home/orca/verdict-core
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KEY="$SCRIPT_DIR/.ssh/id_ed25519"
KNOWN_HOSTS="$HOME/.ssh/known_hosts"

log() { printf '%s\n' "$*" >&2; }
die() { log "$*"; exit 1; }

# Resource name from the lifecycle payload on stdin. Falls back to the instance
# id, for a create that never returned a result.
payload_resource() {
  python3 -c '
import json, re, sys
d = json.load(sys.stdin)
rid = ((d.get("recipeResult") or {}).get("userData") or {}).get("resourceId")
if not rid and d.get("instanceId"):
    rid = "orca-local-docker-" + d["instanceId"]
    rid = re.sub(r"[^a-zA-Z0-9_.-]", "-", rid)[:63]
if not rid:
    sys.exit("No resource id in lifecycle payload")
print(rid)
'
}

container_name() {
  printf '%s' "orca-${ORCA_RECIPE_ID:-local-docker}-${ORCA_VM_INSTANCE_ID:?}" |
    tr -c 'a-zA-Z0-9_.-' '-' | cut -c1-63
}

ssh_port() { docker port "$1" 22/tcp | head -n1 | sed 's/.*://'; }

# The token goes over stdin into a tmpfs, so it never reaches the container
# disk, an image layer or `docker inspect`.
inject_git_auth() {
  local token="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
  [ -n "$token" ] || token="$(gh auth token)" || die "No GitHub token: run 'gh auth login' or export GH_TOKEN"
  printf '%s\n' "$token" |
    docker exec -i -u orca -e HOME=/home/orca "$1" gh auth login --hostname github.com --with-token >&2
  docker exec -u orca -e HOME=/home/orca "$1" gh auth setup-git >&2
}

# Drop our own known_hosts lines for a port (only those with key $2, if given).
# Not `ssh-keygen -R`: it refuses to edit a file with any unrelated bad line.
forget_host() {
  [ -f "$KNOWN_HOSTS" ] || return 0
  local rest
  rest="$(awk -v h="[127.0.0.1]:$1" -v k="${2:-}" '!($1 == h && (k == "" || $3 == k))' "$KNOWN_HOSTS")"
  # Rewrite in place so permissions and a symlinked file survive.
  printf '%s\n' "$rest" >"$KNOWN_HOSTS"
}

# Record the container's host key (read through docker, not the network) and
# wait until sshd accepts the recipe key.
connect_ssh() {
  local name="$1" port host_key=""
  port="$(ssh_port "$name")"
  for _ in $(seq 60); do
    host_key="$(docker exec "$name" cat /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null)" && [ -n "$host_key" ] && break
    sleep 1
  done
  [ -n "$host_key" ] || { docker logs "$name" >&2; die "sshd host key never appeared"; }
  mkdir -p "$(dirname "$KNOWN_HOSTS")"; touch "$KNOWN_HOSTS"
  forget_host "$port"
  printf '[127.0.0.1]:%s %s\n' "$port" "$(cut -d' ' -f1,2 <<<"$host_key")" >>"$KNOWN_HOSTS"
  for _ in $(seq 60); do
    ssh -i "$KEY" -p "$port" -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
      -o UserKnownHostsFile="$KNOWN_HOSTS" orca@127.0.0.1 true 2>/dev/null && return 0
    sleep 1
  done
  docker logs "$name" >&2; die "SSH to $name failed"
}

emit_result() {
  python3 -c '
import json, sys
name, port, key, root = sys.argv[1:]
print(json.dumps({
    "schemaVersion": 1,
    "connection": {"type": "ssh", "projectRoot": root, "target": {
        "label": name, "host": "127.0.0.1", "port": int(port), "username": "orca",
        "identityFile": key, "identitiesOnly": True}},
    "userData": {"provider": "local-docker", "resourceId": name},
}))
' "$1" "$(ssh_port "$1")" "$KEY" "$PROJECT_ROOT"
}
