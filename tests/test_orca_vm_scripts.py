"""Lifecycle scripts of the local-docker Orca recipe, run against stub binaries."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parent.parent / "scripts" / "orca-vm"
NAME = "orca-local-docker-ws1"
LABEL = "dev.verdict.orca.instance"
HOST = "[127.0.0.1]:4022"

DOCKER_STUB = r"""#!/usr/bin/env python3
import json, os, sys
root = os.environ["STUB_DIR"]
args = sys.argv[1:]
with open(root + "/calls", "a") as f:
    f.write(json.dumps(args) + "\n")
state = json.load(open(root + "/containers.json"))
def save():
    json.dump(state, open(root + "/containers.json", "w"))
def flag(name):
    return os.environ.get(name)
if flag("STUB_DAEMON_DOWN") or (
    flag("STUB_INSPECT_FAILS_AFTER_CREATE")
    and args[:2] == ["container", "inspect"]
    and os.path.exists(root + "/created")
):
    sys.exit("Cannot connect to the Docker daemon at unix:///var/run/docker.sock.")
if args[:2] == ["container", "inspect"]:
    name = args[-1]
    if name not in state:
        sys.exit("Error: No such container: " + name)
    if "--format" in args:
        print(state[name].get("owner", ""))
elif args[0] == "port":
    print("127.0.0.1:4022")
elif args[0] in ("create", "run"):
    name = args[args.index("--name") + 1]
    labels = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "--label")
    if flag("STUB_RACE_OWNER"):
        state[name] = {"owner": flag("STUB_RACE_OWNER"), "id": "winner"}
        save()
    if name in state:
        sys.exit("Error response from daemon: Conflict. The container name is already in use.")
    state[name] = {"owner": labels.get("dev.verdict.orca.instance", ""), "id": "created-id"}
    save()
    open(root + "/created", "w").close()
    print("created-id")
    if args[0] == "run" and flag("STUB_FAIL_START"):
        sys.exit("Error response from daemon: failed to start")
elif args[0] == "start" and flag("STUB_FAIL_START"):
    sys.exit("Error response from daemon: failed to start")
elif args[0] == "rm":
    for name in [n for n, c in state.items() if args[-1] in (n, c.get("id"))]:
        del state[name]
    save()
elif args[0] == "exec" and "login" in args and flag("STUB_FAIL_GH_LOGIN"):
    sys.exit("gh: bad token")
elif args[0] == "exec" and "cat" in args:
    print("ssh-ed25519 AAAANEW root@c")
"""


class Recipe:
    def __init__(self, tmp: Path) -> None:
        self.scripts = tmp / "scripts"
        self.scripts.mkdir()
        for script in SOURCE.glob("*.sh"):
            shutil.copy2(script, self.scripts / script.name)
        self.stubs = tmp / "bin"
        self.stubs.mkdir()
        for name, body in {
            "docker": DOCKER_STUB,
            "ssh": "#!/bin/sh\nexit 0\n",
            "gh": "#!/bin/sh\nexit 0\n",
        }.items():
            (self.stubs / name).write_text(body)
            (self.stubs / name).chmod(0o755)
        (self.scripts / ".ssh").mkdir()
        (self.scripts / ".ssh" / "id_ed25519").write_text("stub")
        (self.scripts / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 AAAADESK")
        self.home = tmp / "home"
        (self.home / ".ssh").mkdir(parents=True)
        self.known_hosts = self.home / ".ssh" / "known_hosts"
        self.containers({})

    def containers(self, value: dict[str, dict[str, str]]) -> None:
        (self.stubs / "containers.json").write_text(json.dumps(value))

    def state(self) -> dict[str, dict[str, str]]:
        value: dict[str, dict[str, str]] = json.loads((self.stubs / "containers.json").read_text())
        return value

    def calls(self) -> list[list[str]]:
        log = self.stubs / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def mutations(self) -> list[list[str]]:
        return [c for c in self.calls() if c[0] in {"rm", "stop", "start", "exec", "run", "create"}]

    def run(
        self, script: str, resource: str | None = NAME, instance: str | None = "ws1", **env: str
    ) -> subprocess.CompletedProcess[str]:
        payload: dict[str, object] = {}
        if instance:
            payload["instanceId"] = instance
        if resource:
            payload["recipeResult"] = {"userData": {"resourceId": resource}}
        return subprocess.run(
            ["bash", str(self.scripts / script)],
            input=json.dumps(payload),
            env={
                "PATH": f"{self.stubs}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(self.home),
                "GH_TOKEN": "dummy",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "STUB_DIR": str(self.stubs),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=120,
        )


@pytest.fixture
def recipe(tmp_path: Path) -> Recipe:
    return Recipe(tmp_path)


OWNED = {NAME: {"owner": "ws1"}}


@pytest.mark.parametrize("script", ["destroy.sh", "suspend.sh", "resume.sh"])
@pytest.mark.parametrize(
    ("resource", "containers"),
    [
        ("postgres", {"postgres": {"owner": ""}}),
        ("orca-local-docker-ws2", {"orca-local-docker-ws2": {"owner": "ws2"}}),
        (NAME, {NAME: {"owner": ""}}),
        (NAME, {NAME: {"owner": "ws2"}}),
    ],
    ids=["unrelated", "other-workspace", "unlabelled", "wrong-label"],
)
def test_lifecycle_refuses_a_container_it_does_not_own(
    recipe: Recipe, script: str, resource: str, containers: dict[str, dict[str, str]]
) -> None:
    recipe.containers(containers)
    result = recipe.run(script, resource=resource)
    assert result.returncode != 0, result.stderr
    assert recipe.mutations() == []


def test_payload_instance_must_match_the_environment(recipe: Recipe) -> None:
    recipe.containers(OWNED)
    result = recipe.run("destroy.sh", ORCA_VM_INSTANCE_ID="ws2")
    assert result.returncode != 0
    assert recipe.mutations() == []


def test_create_does_not_reuse_a_container_it_does_not_own(recipe: Recipe) -> None:
    recipe.containers({NAME: {"owner": ""}})
    result = recipe.run("create.sh", ORCA_VM_INSTANCE_ID="ws1")
    assert result.returncode != 0
    assert recipe.mutations() == []


def test_create_labels_the_container_so_destroy_accepts_it(recipe: Recipe) -> None:
    created = recipe.run("create.sh", ORCA_VM_INSTANCE_ID="ws1")
    assert created.returncode == 0, created.stderr
    # A failed create has no recipeResult; the instance id is enough.
    destroyed = recipe.run("destroy.sh", resource=None)
    assert destroyed.returncode == 0, destroyed.stderr
    assert ["rm", "-f", NAME] in recipe.calls()


def test_destroy_treats_a_missing_container_as_gone(recipe: Recipe) -> None:
    result = recipe.run("destroy.sh")
    assert result.returncode == 0, result.stderr
    assert "already gone" in result.stderr


def test_destroy_fails_when_docker_cannot_be_inspected(recipe: Recipe) -> None:
    recipe.containers(OWNED)
    result = recipe.run("destroy.sh", STUB_DAEMON_DOWN="1")
    assert result.returncode != 0
    assert "Cannot connect to the Docker daemon" in result.stderr
    assert "already gone" not in result.stderr


def test_connect_replaces_only_its_own_pins(recipe: Recipe) -> None:
    recipe.containers(OWNED)
    foreign = f"{HOST} ssh-ed25519 AAAAUSER"
    other = "[127.0.0.1]:5000 ssh-ed25519 AAAAOTHER verdict-orca:orca-local-docker-ws2"
    old = f"[127.0.0.1]:3000 ssh-ed25519 AAAAOLD verdict-orca:{NAME}"
    # A stopped container of ours that once had this port.
    reused = f"{HOST} ssh-ed25519 AAAASTALE verdict-orca:orca-local-docker-ws3"
    recipe.known_hosts.write_text("\n".join(["bad line", foreign, other, old, reused]))
    result = recipe.run("resume.sh")
    assert result.returncode == 0, result.stderr
    assert recipe.known_hosts.read_text().splitlines() == [
        "bad line",
        foreign,
        other,
        f"{HOST} ssh-ed25519 AAAANEW verdict-orca:{NAME}",
    ]


def test_destroy_removes_only_this_containers_pin(recipe: Recipe, tmp_path: Path) -> None:
    recipe.containers(OWNED)
    keep = f"{HOST} ssh-ed25519 AAAAUSER"
    real = tmp_path / "dotfiles_known_hosts"
    real.write_text(f"{keep}\n{HOST} ssh-ed25519 AAAAMINE verdict-orca:{NAME}\n")
    real.chmod(0o640)
    recipe.known_hosts.symlink_to(real)
    result = recipe.run("destroy.sh")
    assert result.returncode == 0, result.stderr
    assert recipe.known_hosts.is_symlink()
    assert real.read_text() == f"{keep}\n"
    assert real.stat().st_mode & 0o777 == 0o640


def test_pin_updates_wait_for_the_lock(recipe: Recipe) -> None:
    recipe.containers(OWNED)
    before = f"{HOST} ssh-ed25519 AAAAMINE verdict-orca:{NAME}\n"
    recipe.known_hosts.write_text(before)
    with open(f"{recipe.known_hosts}.verdict-orca.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = recipe.run("destroy.sh", ORCA_DOCKER_KNOWN_HOSTS_LOCK_TIMEOUT="0.2")
    assert result.returncode != 0
    assert "lock" in result.stderr
    assert recipe.known_hosts.read_text() == before
    # The container survives, so Orca can retry the whole destroy.
    assert recipe.mutations() == []


def test_destroy_finds_a_failed_create_under_another_recipe_id(recipe: Recipe) -> None:
    recipe.containers({"orca-other-ws1": {"owner": "ws1"}})
    result = recipe.run("destroy.sh", resource=None, ORCA_RECIPE_ID="other")
    assert result.returncode == 0, result.stderr
    assert ["rm", "-f", "orca-other-ws1"] in recipe.calls()


@pytest.mark.parametrize(
    "failure", ["STUB_FAIL_START", "STUB_FAIL_GH_LOGIN"], ids=["start", "after-connect"]
)
@pytest.mark.parametrize("inspect_dies", ["", "1"], ids=["inspect-ok", "inspect-dies"])
def test_failed_create_removes_what_it_created(
    recipe: Recipe, failure: str, inspect_dies: str
) -> None:
    result = recipe.run(
        "create.sh",
        ORCA_VM_INSTANCE_ID="ws1",
        STUB_INSPECT_FAILS_AFTER_CREATE=inspect_dies,
        **{failure: "1"},
    )
    assert result.returncode != 0
    assert recipe.state() == {}


def test_losing_a_create_race_leaves_the_winner_alone(recipe: Recipe) -> None:
    result = recipe.run("create.sh", ORCA_VM_INSTANCE_ID="ws1", STUB_RACE_OWNER="ws1")
    assert result.returncode != 0
    assert recipe.state() == {NAME: {"owner": "ws1", "id": "winner"}}
    assert [c for c in recipe.calls() if c[0] in {"rm", "start", "exec"}] == []


def test_every_symlink_route_to_known_hosts_shares_one_lock(recipe: Recipe, tmp_path: Path) -> None:
    recipe.containers(OWNED)
    real = tmp_path / "dotfiles_known_hosts"
    real.write_text(f"{HOST} ssh-ed25519 AAAAMINE verdict-orca:{NAME}\n")
    # One home reaches the file through two links, another through a linked ~/.ssh.
    (tmp_path / "hop").symlink_to(real.name)
    recipe.known_hosts.symlink_to(tmp_path / "hop")
    shared = tmp_path / "shared-ssh"
    shared.mkdir()
    (shared / "known_hosts").symlink_to(real)
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    (other_home / ".ssh").symlink_to(shared)
    with open(f"{real}.verdict-orca.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for home in (recipe.home, other_home):
            result = recipe.run(
                "destroy.sh", HOME=str(home), ORCA_DOCKER_KNOWN_HOSTS_LOCK_TIMEOUT="0.2"
            )
            assert result.returncode != 0
            assert "lock" in result.stderr
