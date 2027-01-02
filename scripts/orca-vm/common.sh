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
OWNER_LABEL=dev.verdict.orca.instance

log() { printf '%s\n' "$*" >&2; }
die() { log "$*"; exit 1; }

container_name() {
  printf '%s' "orca-${ORCA_RECIPE_ID:-local-docker}-${ORCA_VM_INSTANCE_ID:?}" |
    tr -c 'a-zA-Z0-9_.-' '-' | cut -c1-63
}

# Set NAME and INSTANCE from the lifecycle payload on stdin. The payload may only
# name the container derived from this workspace's instance id. A create that
# never returned a result has no resource id.
load_payload() {
  local ids instance resource
  ids="$(python3 -c '
import json, sys
d = json.load(sys.stdin)
print(d.get("instanceId") or "")
print(((d.get("recipeResult") or {}).get("userData") or {}).get("resourceId") or "")
')" || die "Unreadable lifecycle payload"
  { read -r instance || true; read -r resource || true; } <<<"$ids"
  [ -z "$instance" ] || [ -z "${ORCA_VM_INSTANCE_ID:-}" ] || [ "$instance" = "$ORCA_VM_INSTANCE_ID" ] ||
    die "Payload instance $instance is not this workspace ($ORCA_VM_INSTANCE_ID)"
  INSTANCE="${ORCA_VM_INSTANCE_ID:-$instance}"
  [ -n "$INSTANCE" ] || die "No instance id in lifecycle payload or environment"
  NAME="$(ORCA_VM_INSTANCE_ID="$INSTANCE" container_name)"
  [ -z "$resource" ] || [ "$resource" = "$NAME" ] ||
    die "Refusing $resource: this workspace owns $NAME"
}

# True if $NAME exists and carries this instance's label, false if it does not
# exist. Exits on any other Docker error, or if the container is not ours.
find_owned() {
  local owner errors status=0
  errors="$(mktemp)"
  owner="$(docker container inspect --format "{{index .Config.Labels \"$OWNER_LABEL\"}}" "$NAME" 2>"$errors")" ||
    status=$?
  local message
  message="$(cat "$errors")"
  rm -f "$errors"
  if [ "$status" -ne 0 ]; then
    grep -qiE 'no such (container|object)' <<<"$message" && return 1
    die "Cannot inspect $NAME: $message"
  fi
  [ "$owner" = "$INSTANCE" ] ||
    die "Refusing $NAME: it is not labelled $OWNER_LABEL=$INSTANCE. Check it and remove it by hand."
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

# update_pins NAME [PORT KEY]: remove the known_hosts lines container NAME added
# and, given a port and a host key, add its current one. Our lines end in "verdict-orca:<name>"; no other line
# is touched, except that a port now ours drops another recipe container's pin.
# Not `ssh-keygen -R`: it refuses to edit a file with any unrelated bad line.
# The lock serialises these scripts only, not ssh's own writes.
update_pins() {
  python3 - "$KNOWN_HOSTS" "${1:?container name}" "${2:-}" "${3:-}" <<'PY'
import fcntl, os, sys, tempfile, time

path, name, port, key = sys.argv[1:]
if not key and not os.path.exists(path):
    sys.exit(0)
os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
path = os.path.realpath(path)
host = f"[127.0.0.1]:{port}".encode()
marker = f"verdict-orca:{name}".encode()


def ours(line):
    fields = line.split()
    if len(fields) < 4 or not fields[3].startswith(b"verdict-orca:"):
        return False
    return fields[3] == marker or (bool(key) and fields[0] == host)


with open(path + ".verdict-orca.lock", "a") as lock:
    deadline = time.monotonic() + float(os.environ.get("ORCA_DOCKER_KNOWN_HOSTS_LOCK_TIMEOUT", "30"))
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() > deadline:
                sys.exit(f"Timed out waiting for the known_hosts lock: {lock.name}")
            time.sleep(0.1)
    try:
        with open(path, "rb") as f:
            old, mode = f.read(), os.fstat(f.fileno()).st_mode & 0o777
    except FileNotFoundError:
        old, mode = b"", 0o600
    lines = [line for line in old.split(b"\n") if not ours(line)]
    if lines[-1:] == [b""]:
        lines.pop()
    if key:
        lines.append(b" ".join([host, *key.encode().split()[:2], marker]))
    new = b"".join(line + b"\n" for line in lines)
    if new != old:
        # Replace atomically so no reader sees a half-written file.
        fd, temp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".verdict-orca-")
        with os.fdopen(fd, "wb") as f:
            f.write(new)
        os.chmod(temp, mode)
        os.replace(temp, path)
PY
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
  update_pins "$name" "$port" "$host_key"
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
