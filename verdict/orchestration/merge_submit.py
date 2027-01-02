"""The one component that may ask GitHub to merge (ADR-052 Amendment 1, A5 and A6).

It is off unless the operator's ``policy.json`` in the repository's external state directory
turns it on. It judges the evidence with ``merge_guard.evaluate``, consumes the pull request's
single claim, judges fresh evidence again, and submits one squash merge pinned to the checked
head. A claim is never rearmed: after one, nothing here submits that pull request again, and
the wait-merge observation reconciles what GitHub did.

Several guards have no trusted source of evidence yet. Their fields are left out, so they
refuse by name.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from verdict.orchestration import merge_guard, merge_origin
from verdict.orchestration.deliver_publish import CommandRunner, run_command
from verdict.repository_identity import RepositoryIdentity, same_repository

Collector = Callable[[], Mapping[str, Any]]
Submitter = Callable[[str, int, str, Path, Path], int]

_SUBMIT_TIMEOUT_S = 120
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class MergeAttempt:
    """What one offer to merge did: ``off``, ``refused``, ``held``, ``abandoned`` or ``submitted``."""

    state: str
    refusals: tuple[str, ...] = ()


def gh_squash_merge(repository: str, pr: int, head_sha: str, identity_dir: Path, cwd: Path) -> int:
    """The pinned command of ADR-052 A1.6, run as the merge identity and no other login."""
    token = _merge_token(identity_dir)
    if token is None:
        raise ValueError("merge identity token unavailable")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_"))}
    env["GH_CONFIG_DIR"] = str(identity_dir)
    env["GH_TOKEN"] = token
    env["GH_PROMPT_DISABLED"] = "1"
    argv = [
        "gh",
        "pr",
        "merge",
        str(pr),
        "--repo",
        repository,
        "--squash",
        "--match-head-commit",
        head_sha,
    ]
    return subprocess.run(
        argv, cwd=cwd, env=env, check=False, capture_output=True, timeout=_SUBMIT_TIMEOUT_S
    ).returncode


def attempt_merge(
    *,
    identity: RepositoryIdentity,
    pr: int,
    head_sha: str,
    collect: Collector | None = None,
    submitter: Submitter = gh_squash_merge,
    runner: CommandRunner = run_command,
) -> MergeAttempt:
    """Offer one open pull request for merge. With the switch off, only the policy is read."""
    try:
        store = merge_origin.repository_home_path(identity) / "merge"
    except (OSError, ValueError):
        return MergeAttempt("off")
    policy = _read_object(store / "policy.json")
    if policy is None or policy.get("merge_enable") is not True:
        return MergeAttempt("off")

    try:
        if merge_origin.repository_home(identity) / "merge" != store:
            return MergeAttempt("refused", ("merge_submit: repository home changed",))
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = (store / "submission.lock").open("a")
    except (OSError, ValueError):
        return MergeAttempt("refused", ("merge_submit: repository home or lock unavailable",))
    with lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return MergeAttempt("refused", ("merge_submit: repository home or lock unavailable",))
        return _attempt_locked(identity, pr, head_sha, collect, submitter, runner, store)


def _attempt_locked(
    identity: RepositoryIdentity,
    pr: int,
    head_sha: str,
    collect: Collector | None,
    submitter: Submitter,
    runner: CommandRunner,
    store: Path,
) -> MergeAttempt:
    policy = _read_object(store / "policy.json")
    if policy is None or policy.get("merge_enable") is not True:
        return MergeAttempt("off")

    def finish(state: str, *refusals: str) -> MergeAttempt:
        _write(
            store / "status" / f"pr-{pr}.json",
            {"state": state, "head_sha": head_sha, "refusals": list(refusals)},
        )
        return MergeAttempt(state, refusals)

    claim_path = store / "claims" / f"pr-{pr}.json"
    if claim_path.exists():
        return finish("held", "merge_submit: the claim is consumed; waiting to observe the result")
    identity_dir = _merge_identity(policy, identity)
    if identity_dir is None:
        return finish("refused", "merge_submit: merge identity unavailable")
    if unresolved := _unresolved_claim(store, identity.repository, runner, besides=pr):
        return finish("refused", unresolved)

    source = collect or (lambda: _live_evidence(identity, pr, runner, store))
    key = (identity.repository, pr, head_sha)
    first = _evidence(store, policy, source, key)
    decision = merge_guard.evaluate(first, policy)
    if not decision.allowed:
        return finish("refused", *decision.refusals)
    if first["head_sha"] != head_sha or first["repository"] != identity.repository:
        return finish("refused", "merge_submit: the evidence is not about this pull request")
    if not _queue_clear(identity, pr, head_sha, runner, store):
        return finish("refused", "merge_submit: merge queue enabled or unreadable")

    record: dict[str, Any] = {
        "repository": identity.repository,
        "pr": pr,
        "head_sha": head_sha,
        "nonce": first["nonce"],
        "state": "claimed",
        "submission_count": 0,
    }
    if not _create_claim(claim_path, record):
        return finish("held", "merge_submit: another controller holds the claim")

    # Everything is read again: the switch, the grant and GitHub may all have moved.
    current = _read_object(store / "policy.json")
    if current is None or current.get("merge_enable") is not True:
        _write(claim_path, {**record, "state": "abandoned"})
        return finish("abandoned", "merge_guard: switch off")
    second = _evidence(store, current, source, key)
    decision = merge_guard.evaluate(second, current)
    moved = any(
        second.get(name) != first.get(name)
        for name in (
            "head_sha",
            "base_sha",
            "signed_payload",
            "signature",
            "anchor_fingerprint",
            "pinned_anchor_fingerprint",
        )
    )
    if not decision.allowed or moved:
        _write(claim_path, {**record, "state": "abandoned"})
        return finish("abandoned", *(decision.refusals or ("merge_submit: evidence moved",)))
    if not _queue_clear(identity, pr, head_sha, runner, store):
        _write(claim_path, {**record, "state": "abandoned"})
        return finish("abandoned", "merge_submit: merge queue enabled or unreadable")

    # Recorded before sending, so an interruption can never lead to a second send.
    record.update(state="submitted", submission_count=1, returncode=None)
    _write(claim_path, record)
    # After an error the request may still have reached GitHub, so the result stays unknown.
    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
        record["returncode"] = submitter(identity.repository, pr, head_sha, identity_dir, store)
    _write(claim_path, record)
    return finish("submitted")


def sent_by_verdict(identity: RepositoryIdentity, pr: int, head_sha: str) -> bool:
    """Whether this component's own merge command for exactly this pull request succeeded.

    With the switch off, only the policy is read and nothing is attributed to Verdict.
    """
    try:
        store = merge_origin.repository_home_path(identity) / "merge"
        policy = _read_object(store / "policy.json")
        if policy is None or policy.get("merge_enable") is not True:
            return False
        if merge_origin.repository_home(identity) / "merge" != store:
            return False
    except (OSError, ValueError):
        return False
    claim = _read_object(store / "claims" / f"pr-{pr}.json") or {}
    repository, number, returncode = (
        claim.get("repository"),
        claim.get("pr"),
        claim.get("returncode"),
    )
    return (
        isinstance(repository, str)
        and same_repository(repository, identity.repository)
        and type(number) is int
        and number == pr
        and claim.get("head_sha") == head_sha
        and claim.get("state") == "submitted"
        and type(returncode) is int
        and returncode == 0
    )


def _evidence(
    store: Path, policy: dict[str, Any], collect: Collector, key: tuple[str, int, str]
) -> dict[str, Any]:
    """Live evidence, with the trust and submission fields only this component may supply."""
    evidence = dict(collect())
    pr = key[1]
    evidence["policy"] = policy
    evidence["policy_sha256"] = _digest(policy)
    evidence["shared_login"] = policy.get("shared_login")
    evidence["server_enforcement_verified"] = policy.get("server_enforcement_verified")
    anchor = _read_object(store / "anchor.json") or {}
    account, public_key = anchor.get("account_id"), anchor.get("public_key")
    evidence["pinned_account_id"] = account
    evidence["pinned_public_key"] = public_key
    evidence["anchor_fingerprint"] = _digest({"account_id": account, "public_key": public_key})
    evidence["pinned_anchor_fingerprint"] = anchor.get("fingerprint")
    evidence["revoked_anchors"] = anchor.get("revoked")
    grant = _read_object(store / "grants" / f"pr-{pr}.json") or {}
    for name in ("account_id", "nonce", "signature", "binding"):
        evidence[name] = grant.get(name)
    evidence["signed_payload"] = {
        "account_id": grant.get("account_id"),
        "nonce": grant.get("nonce"),
        "policy_sha256": evidence["policy_sha256"],
        "binding": grant.get("binding"),
    }
    # This pull request's own claim is settled by the exclusive create, not by the ledger read.
    claims = _claims(store, besides=pr)
    if claims is None:
        evidence["used_nonces"] = evidence["submission_ledger"] = None
        return evidence
    evidence["used_nonces"] = {str(claim.get("nonce")) for claim in claims}
    ledger = {
        (claim.get("repository"), claim.get("pr"), claim.get("head_sha")): {
            "state": claim.get("state"),
            "submission_count": claim.get("submission_count"),
        }
        for claim in claims
    }
    ledger[key] = {"state": "claimed", "submission_count": 0}  # the claim being judged
    evidence["submission_ledger"] = ledger
    return evidence


def _claims(store: Path, *, besides: int) -> list[dict[str, Any]] | None:
    """Every recorded claim but ``besides``; ``None`` when any of them cannot be read."""
    claims: list[dict[str, Any]] = []
    for path in sorted((store / "claims").glob("pr-*.json")):
        if path.name == f"pr-{besides}.json":
            continue
        claim = _read_object(path)
        if claim is None:
            return None
        claims.append(claim)
    return claims


def _unresolved_claim(
    store: Path, repository: str, runner: CommandRunner, *, besides: int
) -> str | None:
    """A failed or unconfirmed attempt stops all automation until the operator resolves it."""
    claims = _claims(store, besides=besides)
    if claims is None:
        return "merge_submit: a claim cannot be read"
    for claim in claims:
        if claim.get("state") == "abandoned":
            continue
        pr, head = claim.get("pr"), claim.get("head_sha")
        if (
            claim.get("state") == "submitted"
            and claim.get("repository") == repository
            and type(pr) is int
            and pr > 0
            and isinstance(head, str)
        ):
            pull = _read_github(runner, f"repos/{repository}/pulls/{pr}", store)
            base, live_head = pull.get("base"), pull.get("head")
            base_repo = base.get("repo") if isinstance(base, dict) else None
            if (
                pull.get("number") == pr
                and pull.get("state") == "closed"
                and isinstance(pull.get("merged_at"), str)
                and bool(pull["merged_at"])
                and isinstance(base_repo, dict)
                and base_repo.get("full_name") == repository
                and isinstance(base, dict)
                and base.get("ref") == "main"
                and isinstance(live_head, dict)
                and live_head.get("sha") == head
                and _on_main(repository, pull.get("merge_commit_sha"), runner, store)
            ):
                continue
        return f"merge_submit: the attempt on pull request {pr} is unresolved"
    return None


def _on_main(repository: str, commit: Any, runner: CommandRunner, cwd: Path) -> bool:
    """Whether GitHub shows the landed commit in the history of ``main`` now."""
    if not isinstance(commit, str) or not _COMMIT_SHA.fullmatch(commit):
        return False
    ref = _read_github(runner, f"repos/{repository}/git/ref/heads/main", cwd).get("object")
    tip = ref.get("sha") if isinstance(ref, dict) else None
    if not isinstance(tip, str) or not _COMMIT_SHA.fullmatch(tip):
        return False
    compared = _read_github(runner, f"repos/{repository}/compare/{commit}...{tip}", cwd)
    return compared.get("status") in ("ahead", "identical")


def _queue_clear(
    identity: RepositoryIdentity, pr: int, head: str, runner: CommandRunner, cwd: Path
) -> bool:
    query = """query($owner:String!,$name:String!,$number:Int!) {
      repository(owner:$owner,name:$name) {
        nameWithOwner
        pullRequest(number:$number) {
          number state headRefOid baseRefName isMergeQueueEnabled
        }
      }
    }"""
    try:
        result = runner(
            [
                "gh",
                "api",
                "graphql",
                "--hostname",
                "github.com",
                "-f",
                f"query={query}",
                "-f",
                f"owner={identity.owner}",
                "-f",
                f"name={identity.name}",
                "-F",
                f"number={pr}",
            ],
            cwd,
        )
        data = json.loads(result.stdout)
        repo = data["data"]["repository"]
        pull = repo["pullRequest"]
        return (
            result.returncode == 0
            and not data.get("errors")
            and repo["nameWithOwner"].casefold() == identity.repository.casefold()
            and pull["number"] == pr
            and pull["state"] == "OPEN"
            and pull["headRefOid"] == head
            and pull["baseRefName"] == "main"
            and pull["isMergeQueueEnabled"] is False
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return False


def _live_evidence(
    identity: RepositoryIdentity, pr: int, runner: CommandRunner, cwd: Path
) -> dict[str, Any]:
    """What can be read with trust today: the repository, the head and the tip of ``main``."""
    repository = identity.repository
    live: dict[str, Any] = {
        "repo_root": str(identity.root),
        "bound_repository": repository,
        "repository": repository,
        "pr": pr,
    }
    pull = _read_github(runner, f"repos/{repository}/pulls/{pr}", cwd)
    head, base = pull.get("head"), pull.get("base")
    if isinstance(head, dict) and isinstance(base, dict) and base.get("ref") == "main":
        live["head_sha"] = head.get("sha")
    tip = _read_github(runner, f"repos/{repository}/git/ref/heads/main", cwd).get("object")
    if isinstance(tip, dict):
        live["base_sha"] = tip.get("sha")
    return live


def _read_github(runner: CommandRunner, path: str, cwd: Path) -> dict[str, Any]:
    result = runner(["gh", "api", path, "--hostname", "github.com"], cwd)
    if result.returncode != 0:
        return {}
    try:
        payload = json.loads(result.stdout)
    except (ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _merge_identity(policy: Mapping[str, Any], identity: RepositoryIdentity) -> Path | None:
    """The merge login's own ``gh`` directory: never the controller's, never in the checkout.

    Its ``hosts.yml`` must itself be a file holding the token, not a link to another. Without
    one ``gh`` may take a token from the system keyring, which can be another login's.
    """
    value = policy.get("merge_identity_dir")
    if not isinstance(value, str) or not Path(value).is_absolute():
        return None
    try:
        directory = Path(value).resolve(strict=True)
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        ambient = {(config / "gh").resolve()}
        if os.environ.get("GH_CONFIG_DIR"):
            ambient.add(Path(os.environ["GH_CONFIG_DIR"]).resolve())
        if directory in ambient:
            return None
        merge_origin.validate_external_path(identity, directory)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return None
    return directory if _merge_token(directory) is not None else None


def _merge_token(directory: Path) -> str | None:
    try:
        # Never follow a link out of the checked directory, into another login or a checkout.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with open(
            directory / "hosts.yml", encoding="utf-8", opener=lambda p, _: os.open(p, flags)
        ) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            hosts = yaml.safe_load(stream)
        token = hosts["github.com"]["oauth_token"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return None
    return token if isinstance(token, str) and token.strip() == token and token else None


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _read_object(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _create_claim(path: Path, record: dict[str, Any]) -> bool:
    """Take the pull request's only claim. Exactly one caller ever gets ``True``."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _sync_directory(path.parent.parent)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)
    return True


def _write(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
