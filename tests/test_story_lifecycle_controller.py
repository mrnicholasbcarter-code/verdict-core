from __future__ import annotations

import fcntl
import subprocess
from pathlib import Path
from typing import Any

import pytest

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.controller import Ports, StoryResult, advance
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryState

REPOSITORY = "Acme/Project"
DIGEST = "b" * 64


class FakeIntake:
    def __init__(self) -> None:
        self.authorizations = 0

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        assert repository == REPOSITORY
        assert issue == 42
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        self.authorizations += 1
        return {"status": "accepted", "authorized": authorize()}


def test_advance_binds_before_start_and_records_research_stage(tmp_path: Path) -> None:
    intake = FakeIntake()
    starts: list[str] = []
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="c" * 40 + "\n", stderr="")

    ports = Ports(
        intake=intake,
        home=tmp_path / "home",
        start_run=starts.append,
        runner=runner,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )
    result = advance(tmp_path / "repo", 42, ports=ports)

    assert result == StoryResult(StoryState.RESEARCH, "story-42-" + "b" * 12)
    assert starts == [result.story_id]
    assert intake.authorizations == 2
    assert calls == []
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", result.story_id)
    entries = ledger.fold()
    kinds = [entry.kind for entry in entries]
    assert kinds.index("story_bound") < kinds.index("intent") < kinds.index("transition")
    transition_entry = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert transition_entry.fields == {
        "from": "INTAKE",
        "to": "RESEARCH",
        "event": "intake_accepted",
        "evidence": {"intake_seq": 7, "content_digest": DIGEST},
    }


def test_controller_does_not_advance_after_run_start_failure(tmp_path: Path) -> None:
    from types import SimpleNamespace

    intake = FakeIntake()
    ports = Ports(
        intake=intake,
        home=tmp_path / "home",
        start_run=lambda _run_id: SimpleNamespace(outcome="BLOCKED", reason="run_refused"),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    result = advance(tmp_path / "repo", 42, ports=ports)

    assert result.state is StoryState.BLOCKED
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", result.story_id)
    assert not any(
        entry.kind == "transition" and entry.fields.get("to") == StoryState.RESEARCH.value
        for entry in ledger.fold()
    )
    repeated = advance(tmp_path / "repo", 42, ports=ports)
    assert repeated == result
    assert (
        sum(
            entry.kind == "transition" and entry.fields.get("to") == StoryState.BLOCKED.value
            for entry in ledger.fold()
        )
        == 1
    )


def test_advance_resumes_without_restarting_bound_run(tmp_path: Path) -> None:
    intake = FakeIntake()
    starts: list[str] = []
    ports = Ports(
        intake=intake,
        home=tmp_path / "home",
        start_run=starts.append,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    first = advance(tmp_path / "repo", 42, ports=ports)
    resumed = advance(tmp_path / "repo", 42, ports=ports)

    assert first == StoryResult(StoryState.RESEARCH, "story-42-" + "b" * 12)
    assert resumed == StoryResult(StoryState.SPECIFY, first.story_id)
    assert starts == [first.story_id]


def test_explicit_uninstalled_specify_port_blocks_with_stage_reason(tmp_path: Path) -> None:
    ports = Ports(
        intake=FakeIntake(),
        home=tmp_path / "home",
        start_run=lambda _run_id: None,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
        specify=NotInstalled("specify"),
    )

    advance(tmp_path / "repo", 42, ports=ports)
    advance(tmp_path / "repo", 42, ports=ports)
    blocked = advance(tmp_path / "repo", 42, ports=ports)

    assert blocked.state is StoryState.BLOCKED
    ledger = StageLedger(
        tmp_path
        / "home"
        / "repos"
        / RepositoryIdentity(tmp_path / "repo", "Acme", "Project").key
        / "lifecycle",
        blocked.story_id,
    )
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "stage_not_installed"
    assert block.fields["stage"] == "specify"


def test_research_base_read_failure_is_blocked_and_persisted(tmp_path: Path) -> None:
    def fail(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("git unavailable")

    ports = Ports(
        intake=FakeIntake(),
        home=tmp_path / "home",
        start_run=lambda _run_id: None,
        runner=fail,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    advance(tmp_path / "repo", 42, ports=ports)
    advance(tmp_path / "repo", 42, ports=ports)
    blocked = advance(tmp_path / "repo", 42, ports=ports)
    assert blocked.state is StoryState.BLOCKED

    ledger = StageLedger(
        tmp_path
        / "home"
        / "repos"
        / RepositoryIdentity(tmp_path / "repo", "Acme", "Project").key
        / "lifecycle",
        "story-42-" + "b" * 12,
    )
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "research_basis_unreadable"


@pytest.mark.parametrize(
    "observation,expected",
    [
        ({}, "DONE"),
        ({"state": "CLOSED"}, "pr_closed_unmerged"),
        ({"consumed_head": "other"}, "merged_head_mismatch"),
        ({"merge_commit_on_base": "yes"}, "merged_head_mismatch"),
        ({"repository": "other/repo"}, "merged_head_mismatch"),
        ({"pr_number": 11}, "merged_head_mismatch"),
        ({"pr_url": "https://github.com/acme/project/pull/11"}, "merged_head_mismatch"),
    ],
)
def test_installed_stages_and_external_merge(
    tmp_path: Path, observation: dict[str, Any], expected: str
) -> None:
    from verdict.story_lifecycle.controller import StageContext, StageResult
    from verdict.story_lifecycle.machine import StoryEvent as E

    repo = tmp_path / "repo"
    proof = tmp_path / "dod.json"
    proof.write_text("{}")
    revisions = iter(["a" * 40, "c" * 40])
    commands = []
    starts: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=next(revisions))

    target = {
        "repository": REPOSITORY,
        "base_branch": "main",
        "head": "h",
        "pr_number": 10,
        "pr_url": "https://github.com/acme/project/pull/10",
    }
    events = {
        StoryState.SPECIFY: (E.DESIGN_STARTED, {}),
        StoryState.WAIT_APPROVAL: (E.DESIGN_APPROVED, {"design_digest": "approved"}),
        StoryState.PLAN: (E.PLAN_CREATED, {"design_reverified": True}),
        StoryState.EXECUTE: (E.RUN_COMPLETED, {}),
        StoryState.VERIFY: (E.VERIFICATION_PASSED, {}),
        StoryState.DELIVER: (E.DELIVERY_PUBLISHED, target),
        StoryState.WAIT_CHECKS: (E.CHECKS_GREEN, target),
        StoryState.READY: (E.MERGE_WAIT_STARTED, target),
        StoryState.WAIT_MERGE: (
            E.MERGE_OBSERVED,
            {
                **target,
                "state": "MERGED",
                "consumed_head": "h",
                "merge_commit": "m",
                "merged_at": "2026-01-01T00:00:00Z",
                "merge_commit_on_base": True,
                **observation,
            },
        ),
        StoryState.CLOSEOUT: (
            E.CLOSEOUT_PASSED,
            {"status": "passed", "evidence": str(proof), "dod_check": True},
        ),
    }
    seen = []

    def dispatch(ctx: StageContext) -> StageResult | None:
        if ctx.state is StoryState.WAIT_MERGE and ctx.state not in seen:
            seen.append(ctx.state)
            return None
        if ctx.state in (StoryState.PLAN, StoryState.EXECUTE):
            assert ctx.execution_base == "c" * 40
            assert ctx.research_basis == "a" * 40
        seen.append(ctx.state)
        return StageResult(*events[ctx.state])

    ports = Ports(
        FakeIntake(),
        tmp_path / "home",
        starts.append,
        runner,
        lambda root: RepositoryIdentity(root, "Acme", "Project"),
        stages={state: dispatch for state in events},
    )
    for _ in range(13):
        result = advance(repo, 42, ports=ports)
    assert starts == [result.story_id]
    assert len(commands) == 2 and all("merge" not in arg for cmd in commands for arg in cmd)
    ledger = StageLedger(
        ports.home / "repos" / ports.resolver(repo).key / "lifecycle", result.story_id
    )
    before = ledger.path.read_bytes()
    assert advance(repo, 42, ports=ports) == result
    assert ledger.path.read_bytes() == before
    entries = ledger.fold()
    merges = [e for e in entries if e.kind == "merge_observed"]
    if expected == "DONE":
        assert result.state is StoryState.DONE
        assert len(merges) == 1 and merges[0].fields["pr_number"] == 10
        assert seen == [
            *[*events, StoryState.CLOSEOUT][:9],
            StoryState.WAIT_MERGE,
            StoryState.CLOSEOUT,
        ]
    else:
        assert result.state is StoryState.BLOCKED and not merges
        assert [e for e in entries if e.kind == "transition"][-1].fields["reason"] == expected


def test_advance_takes_over_abandoned_lease_using_reserved_run_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    home = tmp_path / "home"
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    story_id = "story-42-" + "b" * 12
    state_home = home / "repos" / identity.key / "lifecycle"
    ledger = StageLedger(state_home, story_id)
    abandoned = StoryLease.acquire(ledger, ttl_seconds=30)
    old_fence = abandoned.fence
    fcntl.flock(abandoned._lock_file.fileno(), fcntl.LOCK_UN)
    abandoned._lock_file.close()

    ports = Ports(
        intake=FakeIntake(),
        home=home,
        start_run=lambda _run_id: SimpleNamespace(outcome="BLOCKED", reason="test_stop"),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    from verdict.story_lifecycle import lease as lease_module

    revoked: list[Path] = []
    original_revoke = lease_module._revoke_workers

    def record_revoke(run_dir: Path) -> None:
        revoked.append(run_dir)
        original_revoke(run_dir)

    monkeypatch.setattr(lease_module, "_revoke_workers", record_revoke)
    result = advance(tmp_path / "repo", 42, ports=ports)

    expected_run_dir = home / "repos" / identity.key / "runs" / story_id
    assert result.state is StoryState.BLOCKED
    assert revoked == [expected_run_dir]
    leases = [entry for entry in ledger.fold() if entry.kind == "lease"]
    takeover = next(entry for entry in leases if entry.fields.get("action") == "takeover")
    assert takeover.fence > old_fence
    assert takeover.fields["owner"]
