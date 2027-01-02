"""The merge component: off by default, one claim, one pinned squash merge, never twice."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests.test_merge_guard_guards import _binding, _checks, _review, _scope, _trust
from verdict.orchestration import merge_origin, merge_submit
from verdict.repository_identity import RepositoryIdentity, resolve_repository

HEAD = "a" * 40
BASE = "b" * 40
KEY = Ed25519PrivateKey.from_private_bytes(b"\x01" * 32)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class Bench:
    """A repository with an operator-written merge store that satisfies every guard."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "checkout"
        self.repo.mkdir()
        for args in (
            ["init", "-q"],
            ["remote", "add", "origin", "https://github.com/org/repo.git"],
        ):
            subprocess.run(["git", *args], cwd=self.repo, check=True)
        self.identity: RepositoryIdentity = resolve_repository(self.repo)
        self.store = merge_origin.repository_home(self.identity) / "merge"
        self.identity_dir = root / "merge-identity"
        self.identity_dir.mkdir()
        self.hosts = self.identity_dir / "hosts.yml"
        self.hosts.write_text("github.com:\n  oauth_token: not-a-real-token\n", encoding="utf-8")
        self.policy: dict[str, Any] = {
            "merge_enable": True,
            "shared_login": False,
            "server_enforcement_verified": True,
            "merge_identity_dir": str(self.identity_dir),
        }
        trust = _trust()
        self.binding: dict[str, Any] = dict(trust["binding"])
        self.write("policy.json", self.policy)
        self.write(
            "anchor.json",
            {
                "account_id": trust["account_id"],
                "public_key": trust["pinned_public_key"],
                "fingerprint": trust["anchor_fingerprint"],
                "revoked": [],
            },
        )
        self.sign("nonce-1")
        self.submissions: list[tuple[str, int, str, Path]] = []
        self.live = self.evidence()

    def write(self, name: str, value: Any) -> None:
        path = self.store / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def sign(self, nonce: str) -> None:
        payload = {
            "account_id": "42",
            "nonce": nonce,
            "policy_sha256": hashlib.sha256(_canonical(self.policy)).hexdigest(),
            "binding": self.binding,
        }
        self.write(
            "grants/pr-17.json",
            {
                "account_id": "42",
                "nonce": nonce,
                "binding": self.binding,
                "signature": base64.b64encode(KEY.sign(_canonical(payload))).decode(),
            },
        )

    def evidence(self) -> dict[str, Any]:
        live: dict[str, Any] = {
            **_binding(),
            **_checks(),
            **_review(),
            **_scope(),
            "repo_root": str(self.repo),
            "bound_repository": "org/repo",
            "operator_proof_valid": False,
            "live_binding": dict(self.binding),
            "runtime_trusted": True,
            "runtime_identity": "verdict-controller",
            "candidate_identity": "verdict-worker",
            "candidate_can_read_merge_identity": False,
            "candidate_controls_runtime": False,
            "repository_binding_verified": True,
        }
        return live

    def submit(self, repository: str, pr: int, head: str, identity: Path, cwd: Path) -> int:
        self.submissions.append((repository, pr, head, identity))
        return 0

    def runner(self, argv: Any, cwd: Path | None = None) -> Any:
        assert argv[3:5] == ["--hostname", "github.com"]
        body = {
            "data": {
                "repository": {
                    "nameWithOwner": "org/repo",
                    "pullRequest": {
                        "number": 17,
                        "state": "OPEN",
                        "headRefOid": HEAD,
                        "baseRefName": "main",
                        "isMergeQueueEnabled": False,
                    },
                }
            }
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    def attempt(
        self, collect: Callable[[], dict[str, Any]] | None = None, submitter: Any = None
    ) -> merge_submit.MergeAttempt:
        return merge_submit.attempt_merge(
            identity=self.identity,
            pr=17,
            head_sha=HEAD,
            collect=collect or (lambda: dict(self.live)),
            submitter=submitter or self.submit,
            runner=self.runner,
        )

    def claim(self) -> dict[str, Any] | None:
        path = self.store / "claims" / "pr-17.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GH_CONFIG_DIR", raising=False)
    return Bench(tmp_path)


def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("nothing may run while the switch is off")


@pytest.mark.parametrize("policy", [None, {}, {"merge_enable": "true"}, {"merge_enable": 1}, "x"])
def test_switch_off_reads_and_runs_nothing(
    bench: Bench, policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    if policy is None:
        (bench.store / "policy.json").unlink()
    else:
        bench.write("policy.json", policy)

    monkeypatch.setattr(subprocess, "run", _must_not_run)
    result = bench.attempt(collect=_must_not_run, submitter=_must_not_run)

    assert result.state == "off"
    assert bench.claim() is None
    assert not (bench.store / "status").exists()


def test_enabled_policy_requires_validated_worktrees(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def invalid(_identity: RepositoryIdentity) -> Path:
        raise ValueError("worktrees unresolved")

    monkeypatch.setattr(merge_origin, "repository_home", invalid)
    result = bench.attempt(collect=_must_not_run, submitter=_must_not_run)

    assert result.state == "refused"
    assert bench.claim() is None


def test_lock_failure_refuses_without_claim(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: Any) -> None:
        raise OSError("lock unavailable")

    monkeypatch.setattr(merge_submit.fcntl, "flock", unavailable)
    result = bench.attempt(collect=_must_not_run, submitter=_must_not_run)

    assert result.state == "refused"
    assert bench.claim() is None


def test_complete_evidence_submits_once_and_never_again(bench: Bench) -> None:
    first = bench.attempt()
    second = bench.attempt()

    assert (first.state, first.refusals) == ("submitted", ())
    assert second.state == "held"
    assert bench.submissions == [("org/repo", 17, HEAD, bench.identity_dir.resolve())]
    assert bench.claim() == {
        "repository": "org/repo",
        "pr": 17,
        "head_sha": HEAD,
        "nonce": "nonce-1",
        "state": "submitted",
        "submission_count": 1,
        "returncode": 0,
    }


def test_a_missing_signature_refuses_by_name(bench: Bench) -> None:
    (bench.store / "grants" / "pr-17.json").unlink()

    result = bench.attempt()

    assert result.state == "refused"
    assert any(refusal.startswith("merge_trust:") for refusal in result.refusals)
    assert bench.claim() is None and bench.submissions == []


def test_a_forged_signature_refuses(bench: Bench) -> None:
    bench.policy["shared_login"] = False
    bench.write("policy.json", {**bench.policy, "extra": 1})  # signed digest no longer matches

    result = bench.attempt()

    assert "merge_trust: signature invalid" in result.refusals
    assert bench.submissions == []


def test_a_same_family_review_refuses(bench: Bench) -> None:
    bench.live["reviewer_family"] = "claude"

    result = bench.attempt()

    assert "merge_review: reviewer family is not independent" in result.refusals
    assert bench.claim() is None and bench.submissions == []


@pytest.mark.parametrize("moved", ["head_sha", "base_sha"])
def test_a_head_or_base_that_moves_after_the_claim_is_not_merged(bench: Bench, moved: str) -> None:
    reads: list[dict[str, Any]] = []

    def collect() -> dict[str, Any]:
        live = dict(bench.live)
        if reads:
            live[moved] = "c" * 40
        reads.append(live)
        return live

    result = bench.attempt(collect=collect)

    assert result.state == "abandoned"
    assert bench.submissions == []
    assert (bench.claim() or {}).get("state") == "abandoned"
    assert bench.attempt().state == "held"  # the signed grant is consumed, not rearmed


def test_a_switch_turned_off_after_the_claim_stops_the_merge(bench: Bench) -> None:
    def collect() -> dict[str, Any]:
        if bench.claim() is not None:
            raise AssertionError("no second read is needed once the switch is off")
        return dict(bench.live)

    real_create = merge_submit._create_claim

    def create_then_disable(path: Path, record: dict[str, Any]) -> bool:
        created = real_create(path, record)
        bench.write("policy.json", {"merge_enable": False})
        return created

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(merge_submit, "_create_claim", create_then_disable)
        result = bench.attempt(collect=collect)

    assert result.state == "abandoned"
    assert bench.submissions == []


@pytest.mark.parametrize("change", ["binding", "policy", "anchor"])
def test_changed_signed_authorization_is_abandoned(bench: Bench, change: str) -> None:
    decisions: list[bool] = []
    real_evaluate = merge_submit.merge_guard.evaluate

    def evaluate(evidence: dict[str, Any], policy: dict[str, Any]) -> Any:
        decision = real_evaluate(evidence, policy)
        decisions.append(decision.allowed)
        return decision

    def collect() -> dict[str, Any]:
        live = dict(bench.live)
        if bench.claim() is not None:
            if change == "binding":
                bench.binding["run"] = "another-run"
                live["live_binding"] = dict(bench.binding)
                live["run_id"] = live["ledger_run_id"] = "another-run"
                bench.sign("nonce-1")
            elif change == "anchor":
                key = Ed25519PrivateKey.from_private_bytes(b"\x02" * 32)
                public_key = base64.b64encode(
                    key.public_key().public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw
                    )
                ).decode()
                anchor = {
                    "account_id": "42",
                    "public_key": public_key,
                    "fingerprint": hashlib.sha256(
                        _canonical({"account_id": "42", "public_key": public_key})
                    ).hexdigest(),
                    "revoked": [],
                }
                bench.write("anchor.json", anchor)
                grant = json.loads((bench.store / "grants" / "pr-17.json").read_text())
                payload = {
                    "account_id": grant["account_id"],
                    "nonce": grant["nonce"],
                    "binding": grant["binding"],
                    "policy_sha256": hashlib.sha256(_canonical(bench.policy)).hexdigest(),
                }
                grant["signature"] = base64.b64encode(key.sign(_canonical(payload))).decode()
                bench.write("grants/pr-17.json", grant)
        return live

    # Policy is read before collect, so replace it immediately after the first claim.
    real_create = merge_submit._create_claim

    def create(path: Path, record: dict[str, Any]) -> bool:
        created = real_create(path, record)
        if change == "policy":
            new_identity = bench.identity_dir.parent / "other-identity"
            new_identity.mkdir()
            (new_identity / "hosts.yml").write_text(bench.hosts.read_text(), encoding="utf-8")
            bench.policy["merge_identity_dir"] = str(new_identity)
            bench.write("policy.json", bench.policy)
            bench.sign("nonce-1")
        return created

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(merge_submit, "_create_claim", create)
        patch.setattr(merge_submit.merge_guard, "evaluate", evaluate)
        result = bench.attempt(collect=collect)

    assert decisions == [True, True]
    assert result.state == "abandoned"
    assert result.refusals == ("merge_submit: evidence moved",)
    assert (bench.claim() or {}).get("state") == "abandoned"
    assert bench.submissions == []


def test_concurrent_offer_cannot_pass_an_unresolved_submission(bench: Bench) -> None:
    entered = threading.Event()
    release = threading.Event()
    results: list[merge_submit.MergeAttempt] = []

    def lost(*_args: Any) -> int:
        entered.set()
        assert release.wait(10)
        raise subprocess.TimeoutExpired("gh", 1)

    thread = threading.Thread(target=lambda: results.append(bench.attempt(submitter=lost)))
    thread.start()
    try:
        assert entered.wait(10)
        other = merge_submit.attempt_merge(
            identity=bench.identity, pr=18, head_sha=HEAD, collect=_must_not_run
        )
        assert other.state == "refused"
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert results[0].state == "submitted"
    other = merge_submit.attempt_merge(
        identity=bench.identity, pr=18, head_sha=HEAD, collect=_must_not_run
    )
    assert other.state == "refused"
    assert "unresolved" in other.refusals[0]
    assert not (bench.store / "claims" / "pr-18.json").exists()


def test_a_second_controller_that_loses_the_claim_does_not_submit(bench: Bench) -> None:
    def collect() -> dict[str, Any]:
        bench.write("claims/pr-17.json", {"state": "claimed"})  # the other controller won
        return dict(bench.live)

    result = bench.attempt(collect=collect)

    assert result.state == "held"
    assert bench.submissions == []


def test_a_lost_reply_is_never_resubmitted(bench: Bench) -> None:
    def lost(*_args: Any) -> int:
        raise subprocess.TimeoutExpired("gh", 1)

    first = bench.attempt(submitter=lost)
    second = bench.attempt(submitter=_must_not_run)

    assert first.state == "submitted"
    assert second.state == "held"
    assert (bench.claim() or {}).get("returncode", "absent") is None


@pytest.mark.parametrize("identity", [None, "relative/dir", "checkout", "ambient"])
def test_an_unusable_merge_identity_refuses_before_any_claim(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, identity: str | None
) -> None:
    if identity == "checkout":
        identity = str(bench.repo)
    if identity == "ambient":
        identity = str(bench.identity_dir)
        monkeypatch.setenv("GH_CONFIG_DIR", identity)
    bench.policy["merge_identity_dir"] = identity
    bench.write("policy.json", bench.policy)
    bench.sign("nonce-1")

    result = bench.attempt()

    assert result.refusals == ("merge_submit: merge identity unavailable",)
    assert bench.claim() is None and bench.submissions == []


def test_the_command_is_pinned_and_uses_only_the_merge_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def run(argv: list[str], **kwargs: Any) -> Any:
        seen.update(argv=argv, **kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("GH_TOKEN", "operator-token")
    monkeypatch.setenv("GITHUB_TOKEN", "operator-token")
    monkeypatch.setattr(merge_submit.subprocess, "run", run)
    (tmp_path / "id").mkdir()
    (tmp_path / "id" / "hosts.yml").write_text(
        "github.com:\n  oauth_token: dedicated-test-token\n", encoding="utf-8"
    )

    assert merge_submit.gh_squash_merge("org/repo", 17, HEAD, tmp_path / "id", tmp_path) == 0
    assert seen["argv"] == [
        "gh",
        "pr",
        "merge",
        "17",
        "--repo",
        "org/repo",
        "--squash",
        "--match-head-commit",
        HEAD,
    ]
    assert seen["env"]["GH_CONFIG_DIR"] == str(tmp_path / "id")
    assert seen["env"]["GH_TOKEN"] == "dedicated-test-token"
    assert "GITHUB_TOKEN" not in seen["env"]
    assert seen["cwd"] == tmp_path and seen["timeout"] > 0


def test_production_evidence_names_what_has_no_trusted_source_yet(bench: Bench) -> None:
    def runner(argv: list[str], cwd: Path | None = None) -> Any:
        body = (
            {"head": {"sha": HEAD}, "base": {"ref": "main"}}
            if "/pulls/17" in argv[2]
            else {"object": {"sha": BASE}}
        )
        return SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    result = merge_submit.attempt_merge(
        identity=bench.identity, pr=17, head_sha=HEAD, runner=runner, submitter=_must_not_run
    )

    assert result.state == "refused"
    named = " ".join(result.refusals)
    for guard in ("trust", "binding", "checks", "review", "scope", "isolation"):
        assert f"merge_{guard}: missing or unreadable" in named
    assert "merge_origin:" not in named
    status = json.loads((bench.store / "status" / "pr-17.json").read_text(encoding="utf-8"))
    assert status == {"state": "refused", "head_sha": HEAD, "refusals": list(result.refusals)}
    assert bench.claim() is None


MERGE = "e" * 40
TIP = "f" * 40


def _github(bench: Bench, pull: dict[str, Any], compare: Any = "ahead") -> Callable[..., Any]:
    """Answer the reads that reconcile pull request 9; anything else goes to the bench."""
    original = bench.runner

    def runner(argv: Any, cwd: Path | None = None) -> Any:
        assert argv[3:5] == ["--hostname", "github.com"]
        answers: dict[str, Any] = {
            "repos/org/repo/pulls/9": pull,
            "repos/org/repo/git/ref/heads/main": {"object": {"sha": TIP}},
            f"repos/org/repo/compare/{MERGE}...{TIP}": {"status": compare},
        }
        if argv[2] not in answers:
            return original(argv, cwd)
        failed = answers[argv[2]] == {"status": None}
        return SimpleNamespace(returncode=int(failed), stdout=json.dumps(answers[argv[2]]))

    return runner


def _merged_pull() -> dict[str, Any]:
    return {
        "number": 9,
        "state": "closed",
        "merged_at": "2027-01-01T00:00:00Z",
        "merge_commit_sha": MERGE,
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
        "head": {"sha": "d" * 40},
    }


@pytest.mark.parametrize(
    "earlier",
    [
        {"state": "submitted", "returncode": 1},
        {"state": "submitted", "returncode": None},
        {"state": "claimed"},
        "unreadable",
    ],
)
def test_an_unresolved_earlier_attempt_stops_all_merging(bench: Bench, earlier: Any) -> None:
    record = earlier if isinstance(earlier, str) else {"pr": 9, **earlier}
    bench.write("claims/pr-9.json", record)

    result = bench.attempt()

    assert result.state == "refused"
    assert result.refusals[0].startswith("merge_submit:")
    assert bench.claim() is None and bench.submissions == []


def test_a_used_grant_cannot_be_replayed_on_another_pull_request(bench: Bench) -> None:
    bench.write(
        "claims/pr-9.json",
        {
            "repository": "org/repo",
            "pr": 9,
            "head_sha": "d" * 40,
            "nonce": "nonce-1",
            "state": "submitted",
            "submission_count": 1,
            "returncode": 0,
        },
    )

    bench.runner = _github(bench, _merged_pull())  # type: ignore[method-assign]
    result = bench.attempt()

    assert "merge_trust: confirmation replayed" in result.refusals
    assert bench.submissions == []


@pytest.mark.parametrize(
    "hosts",
    [None, "", "github.com:\n  user: merge-bot\n", "other.example:\n  oauth_token: x\n", "["],
)
def test_a_merge_identity_without_its_own_token_refuses(bench: Bench, hosts: str | None) -> None:
    if hosts is None:
        bench.hosts.unlink()
    else:
        bench.hosts.write_text(hosts, encoding="utf-8")

    result = bench.attempt()

    assert result.refusals == ("merge_submit: merge identity unavailable",)
    assert bench.submissions == []


def test_missing_token_at_send_never_runs_gh(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    real_create = merge_submit._create_claim

    def create(path: Path, record: dict[str, Any]) -> bool:
        created = real_create(path, record)
        bench.hosts.unlink()
        return created

    real_run = subprocess.run

    def run(argv: Any, **kwargs: Any) -> Any:
        assert argv[0] != "gh"
        return real_run(argv, **kwargs)

    monkeypatch.setattr(merge_submit, "_create_claim", create)
    monkeypatch.setattr(merge_submit.subprocess, "run", run)
    result = bench.attempt(submitter=merge_submit.gh_squash_merge)
    assert result.state == "submitted"
    assert (bench.claim() or {})["returncode"] is None


@pytest.mark.parametrize("second", [False, True])
def test_merge_queue_or_missing_queue_proof_refuses(bench: Bench, second: bool) -> None:
    reads = 0
    original = bench.runner

    def runner(argv: Any, cwd: Path | None = None) -> Any:
        nonlocal reads
        reads += 1
        result = original(argv, cwd)
        body = json.loads(result.stdout)
        if not second or reads == 2:
            body["data"]["repository"]["pullRequest"]["isMergeQueueEnabled"] = True
        return SimpleNamespace(returncode=0, stdout=json.dumps(body))

    bench.runner = runner  # type: ignore[method-assign]
    result = bench.attempt()
    assert result.state == ("abandoned" if second else "refused")
    assert "merge queue" in result.refusals[0]
    assert bench.submissions == []


@pytest.mark.parametrize("response", [{}, {"errors": [{"message": "unavailable"}]}])
def test_unreadable_queue_preflight_refuses(bench: Bench, response: Any) -> None:
    def runner(argv: Any, cwd: Path | None = None) -> Any:
        return SimpleNamespace(returncode=0, stdout=json.dumps(response))

    bench.runner = runner  # type: ignore[method-assign]
    assert bench.attempt().state == "refused"
    assert bench.claim() is None


@pytest.mark.parametrize(
    "changed",
    [
        "unmerged",
        "repository",
        "number",
        "head",
        "other-base",
        "no-merge-commit",
        "malformed-merge-commit",
        "behind",
        "diverged",
        "compare-unreadable",
    ],
)
def test_successful_command_stays_unresolved_without_exact_merge_confirmation(
    bench: Bench, changed: str
) -> None:
    bench.write(
        "claims/pr-9.json",
        {
            "state": "submitted",
            "returncode": 0,
            "repository": "org/repo",
            "pr": 9,
            "head_sha": "d" * 40,
            "nonce": "different",
        },
    )
    pull = _merged_pull()
    compare: str | None = "ahead"
    if changed == "unmerged":
        pull["merged_at"] = None
    elif changed == "repository":
        pull["base"]["repo"]["full_name"] = "other/repo"
    elif changed == "number":
        pull["number"] = 10
    elif changed == "head":
        pull["head"]["sha"] = HEAD
    elif changed == "other-base":
        pull["base"]["ref"] = "release"
    elif changed == "no-merge-commit":
        del pull["merge_commit_sha"]
    elif changed == "malformed-merge-commit":
        pull["merge_commit_sha"] = "main"
    elif changed == "compare-unreadable":
        compare = None
    else:
        compare = changed

    bench.runner = _github(bench, pull, compare)  # type: ignore[method-assign]
    result = bench.attempt()
    assert result.state == "refused"
    assert "unresolved" in result.refusals[0]
    assert bench.claim() is None


@pytest.mark.parametrize("compare", ["ahead", "identical"])
def test_confirmed_merge_releases_hold_for_another_pr(bench: Bench, compare: str) -> None:
    bench.write(
        "claims/pr-9.json",
        {
            "state": "submitted",
            "returncode": 0,
            "repository": "org/repo",
            "pr": 9,
            "head_sha": "d" * 40,
            "nonce": "different",
            "submission_count": 1,
        },
    )
    bench.runner = _github(bench, _merged_pull(), compare)  # type: ignore[method-assign]
    assert bench.attempt().state == "submitted"
    assert len(bench.submissions) == 1


def test_claim_parent_sync_failure_prevents_submission(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = merge_submit._sync_directory

    def sync(path: Path) -> None:
        if path == bench.store:
            raise OSError("directory sync failed")
        original(path)

    monkeypatch.setattr(merge_submit, "_sync_directory", sync)
    with pytest.raises(OSError, match="directory sync failed"):
        bench.attempt()
    assert bench.submissions == []
    assert bench.claim() is None


def test_identity_in_sibling_worktree_refuses(bench: Bench) -> None:
    subprocess.run(["git", "config", "user.name", "Test"], cwd=bench.repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=bench.repo, check=True
    )
    subprocess.run(["git", "commit", "--allow-empty", "-qm", "fixture"], cwd=bench.repo, check=True)
    sibling = bench.repo.parent / "sibling"
    subprocess.run(["git", "worktree", "add", "--detach", str(sibling)], cwd=bench.repo, check=True)
    directory = sibling / "credentials"
    directory.mkdir()
    (directory / "hosts.yml").write_text(bench.hosts.read_text(), encoding="utf-8")
    bench.policy["merge_identity_dir"] = str(directory)
    bench.write("policy.json", bench.policy)
    result = bench.attempt()
    assert result.refusals == ("merge_submit: merge identity unavailable",)
    assert bench.claim() is None


def test_unavailable_worktree_listing_refuses_identity(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_validate = merge_origin.validate_external_path

    def validate(identity: RepositoryIdentity, directory: Path) -> None:
        if directory == bench.identity_dir.resolve():
            raise ValueError("worktrees unresolved")
        real_validate(identity, directory)

    monkeypatch.setattr(merge_origin, "validate_external_path", validate)
    assert bench.attempt().refusals == ("merge_submit: merge identity unavailable",)
    assert bench.claim() is None


@pytest.mark.parametrize("target", ["controller", "checkout", "hardlink"])
def test_a_linked_hosts_file_is_not_the_merge_identity(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    config = bench.repo.parent / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    directory = bench.repo if target == "checkout" else config / "gh"
    directory.mkdir(parents=True, exist_ok=True)
    other = directory / "hosts.yml"
    other.write_text(bench.hosts.read_text(), encoding="utf-8")
    bench.hosts.unlink()
    if target == "hardlink":
        bench.hosts.hardlink_to(other)
    else:
        bench.hosts.symlink_to(other)

    result = bench.attempt()

    assert result.refusals == ("merge_submit: merge identity unavailable",)
    assert bench.claim() is None and bench.submissions == []
    monkeypatch.setattr(subprocess, "run", _must_not_run)
    with pytest.raises(ValueError, match="token unavailable"):
        merge_submit.gh_squash_merge("org/repo", 17, HEAD, bench.identity_dir, bench.store)


def _sent(**changes: Any) -> dict[str, Any]:
    return {
        "repository": "org/repo",
        "pr": 17,
        "head_sha": HEAD,
        "state": "submitted",
        "returncode": 0,
        **changes,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"repository": "other/repo"},
        {"repository": None},
        {"pr": 9},
        {"pr": "17"},
        {"head_sha": "d" * 40},
        {"returncode": False},
    ],
)
def test_only_this_pull_requests_own_claim_counts_as_sent(
    bench: Bench, changes: dict[str, Any]
) -> None:
    bench.write("claims/pr-17.json", _sent(**changes))

    assert merge_submit.sent_by_verdict(bench.identity, 17, HEAD) is False


def test_its_own_claim_counts_as_sent(bench: Bench) -> None:
    bench.write("claims/pr-17.json", _sent(repository="Org/Repo"))

    assert merge_submit.sent_by_verdict(bench.identity, 17, HEAD) is True


@pytest.mark.parametrize("policy", [None, {}, {"merge_enable": False}, {"merge_enable": 1}])
def test_nothing_counts_as_sent_with_the_switch_off(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, policy: Any
) -> None:
    bench.write("claims/pr-17.json", _sent())
    if policy is None:
        (bench.store / "policy.json").unlink()
    else:
        bench.write("policy.json", policy)
    monkeypatch.setattr(subprocess, "run", _must_not_run)

    assert merge_submit.sent_by_verdict(bench.identity, 17, HEAD) is False


def test_a_fifo_hosts_file_refuses_without_blocking(bench: Bench) -> None:
    bench.hosts.unlink()
    os.mkfifo(bench.hosts)
    results: list[merge_submit.MergeAttempt] = []

    thread = threading.Thread(target=lambda: results.append(bench.attempt()), daemon=True)
    thread.start()
    thread.join(timeout=30)
    blocked = thread.is_alive()
    if blocked:
        os.close(os.open(bench.hosts, os.O_WRONLY | os.O_NONBLOCK))  # free the reader
        thread.join(timeout=10)

    assert not blocked
    assert results[0].refusals == ("merge_submit: merge identity unavailable",)
    assert bench.claim() is None and bench.submissions == []


@pytest.mark.parametrize("returncode", ["missing", None, "0", 0.0])
def test_a_claim_without_an_integer_returncode_does_not_count_as_sent(
    bench: Bench, returncode: Any
) -> None:
    claim = _sent(returncode=returncode)
    if returncode == "missing":
        del claim["returncode"]
    bench.write("claims/pr-17.json", claim)

    assert merge_submit.sent_by_verdict(bench.identity, 17, HEAD) is False
