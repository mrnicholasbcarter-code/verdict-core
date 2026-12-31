"""Deterministic research basis and external merge observation."""

import subprocess
from pathlib import Path

import pytest

from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import (
    InvalidTransitionError,
    StoryEvent,
    StoryState,
    active_merge_wait,
    transition,
)
from verdict.story_lifecycle.research import ResearchBasis, source_revisions


def test_research_basis_with_lost_lease_writes_nothing(tmp_path: Path) -> None:
    import subprocess

    from verdict.story_lifecycle.lease import LockLostError, StoryLease

    ledger = StageLedger(tmp_path, "story-research-lock-lost")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    lock = ledger.directory / "lock"
    lock.rename(ledger.directory / "old-lock")
    lock.touch()
    before = ledger.path.read_bytes()
    basis = ResearchBasis(
        ledger,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="a" * 40 + "\n", stderr=""
        ),
        lease=lease,
    )

    with pytest.raises(LockLostError):
        basis.record(tmp_path, fence=lease.fence)

    assert ledger.path.read_bytes() == before
    with pytest.raises(LockLostError):
        lease.release()


def test_research_basis_reads_git_without_model_and_records_only_base(tmp_path: Path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\n", stderr="")

    ledger = StageLedger(tmp_path, "story")
    basis = ResearchBasis(ledger, runner=runner)
    revision = basis.record(tmp_path, fence=1)
    entry = ledger.fold()[0]
    assert revision == "a" * 40
    assert entry.kind == "research_basis"
    assert entry.fields == {"base_revision": "a" * 40}
    assert calls and "git" in calls[0]


def test_research_basis_refuses_record_after_specify(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-late-research")
    ledger.append("transition", {"from": "RESEARCH", "to": "SPECIFY"}, fence=1)
    with pytest.raises(ValueError, match="research_basis_too_late"):
        ResearchBasis(ledger).record(tmp_path, fence=1)


def test_research_basis_reentry_reuses_recorded_basis_after_specify(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-research-reentry")
    original_revision = "a" * 40
    ledger.append("research_basis", {"base_revision": original_revision}, fence=1)
    ledger.append("transition", {"from": "RESEARCH", "to": "SPECIFY"}, fence=1)

    revision = ResearchBasis(ledger).record(tmp_path, fence=1)

    assert revision == original_revision
    assert [entry.kind for entry in ledger.fold()] == ["research_basis", "transition"]


def test_research_basis_read_failure_blocks(tmp_path: Path):
    def fail(argv, **kwargs):
        raise OSError("no git")

    with pytest.raises(ValueError, match="research_basis_unreadable"):
        ResearchBasis(StageLedger(tmp_path, "story"), runner=fail).record(tmp_path, fence=1)


def test_execution_base_is_pinned_after_approval_at_fresh_head(tmp_path: Path) -> None:
    revisions = iter(["a" * 40, "b" * 40])

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=next(revisions) + "\n", stderr="")

    ledger = StageLedger(tmp_path, "story-execution-base")
    basis = ResearchBasis(ledger, runner=runner)
    assert basis.record(tmp_path, fence=1) == "a" * 40
    ledger.append("design_approved", {"design_digest": "digest"}, fence=1)
    assert basis.pin_execution_base(tmp_path, approved=True, fence=1) == "b" * 40
    entries = ledger.fold()
    assert entries[-1].kind == "execution_base"
    assert entries[-1].fields == {"base_revision": "b" * 40}
    assert basis.pin_execution_base(tmp_path, approved=True, fence=2) == "b" * 40
    assert len([entry for entry in ledger.fold() if entry.kind == "execution_base"]) == 1


def test_execution_base_refuses_pin_after_execute(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-late-execution-base")
    ledger.append("design_approved", {"design_digest": "digest"}, fence=1)
    ledger.append("transition", {"from": "PLAN", "to": "EXECUTE"}, fence=1)
    basis = ResearchBasis(ledger)
    with pytest.raises(ValueError, match="execution_base_too_late"):
        basis.pin_execution_base(tmp_path, approved=True, fence=1)


def test_source_revisions_come_from_actual_evidence_sources():
    evidence = {
        "sources": [
            {"path": "src/a.py", "revision": "rev-a"},
            {"path": "new/file.py", "revision": "rev-new"},
        ]
    }
    assert source_revisions(evidence) == {"src/a.py": "rev-a", "new/file.py": "rev-new"}


def test_external_merge_requires_exact_recorded_head_and_records_event(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story")
    kwargs = {"ledger": ledger, "fence": 1}
    named = {
        "repository": "Acme/Project",
        "base_branch": "main",
        "head": "h1",
        "pr_url": "https://github.com/acme/project/pull/1",
    }
    for missing in named:
        unnamed = {key: value for key, value in named.items() if key != missing}
        with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
            transition(StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, unnamed, **kwargs)
    assert ledger.fold() == []
    transition(StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, named, **kwargs)
    invalid = {
        "state": "MERGED",
        "repository": "Acme/Project",
        "base_branch": "main",
        "head": "h2",
        "consumed_head": "h1",
        "pr_url": "https://github.com/acme/project/pull/1",
        "merge_commit": "m",
        "merge_commit_on_base": True,
    }
    with pytest.raises(Exception, match="merged_head_mismatch"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, invalid, **kwargs)
    forged_binding = {**invalid, "head": "h1", "consumed_head": "h1", "base_branch": "release"}
    with pytest.raises(Exception, match="merged_head_mismatch"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, forged_binding, **kwargs)
    assert [entry.fields["event"] for entry in ledger.fold()] == [
        StoryEvent.MERGE_WAIT_STARTED.value
    ]
    valid = {**invalid, "head": "h1", "consumed_head": "h1"}
    assert (
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, valid, **kwargs)
        == StoryState.CLOSEOUT
    )
    assert ledger.fold()[-1].fields["event"] == "merge_observed"


@pytest.mark.parametrize("url", [None, "https://github.com/acme/project/pull/1"])
def test_merge_needs_a_wait_that_names_its_pull_request(tmp_path: Path, url: str | None):
    ledger = StageLedger(tmp_path, "story-unnamed-pull-request")
    kwargs = {"ledger": ledger, "fence": 1}
    wait = {"repository": "Acme/Project", "base_branch": "main", "head": "h1"}
    # Only an older release could record such a wait: the transition refuses it now.
    ledger.append(
        "transition",
        {"from": "READY", "to": "WAIT_MERGE", "event": "merge_wait_started", "evidence": wait},
        fence=1,
    )
    merged = {
        **wait,
        "state": "MERGED",
        "consumed_head": "h1",
        "merge_commit": "m",
        "merge_commit_on_base": True,
    } | ({"pr_url": url} if url else {})
    before = ledger.fold()
    with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, merged, **kwargs)
    assert ledger.fold() == before


def test_old_merge_wait_cannot_override_later_story_state(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story-stale-merge")
    kwargs = {"ledger": ledger, "fence": 1}
    transition(
        StoryState.READY,
        StoryEvent.MERGE_WAIT_STARTED,
        {
            "repository": "Acme/Project",
            "base_branch": "main",
            "head": "h1",
            "pr_url": "https://github.com/acme/project/pull/1",
        },
        **kwargs,
    )
    transition(StoryState.WAIT_MERGE, StoryEvent.BLOCK, {"reason": "operator_hold"}, **kwargs)
    evidence = {
        "state": "MERGED",
        "repository": "Acme/Project",
        "base_branch": "main",
        "head": "h1",
        "consumed_head": "h1",
        "merge_commit": "m",
        "merge_commit_on_base": True,
    }
    with pytest.raises(Exception, match="invalid_transition"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, evidence, **kwargs)


def test_recovery_does_not_revive_an_ended_merge_wait(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story-ended-merge")
    kwargs = {"ledger": ledger, "fence": 1}
    wait = {
        "repository": "Acme/Project",
        "base_branch": "main",
        "head": "h1",
        "pr_url": "https://github.com/acme/project/pull/1",
    }
    transition(StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, wait, **kwargs)
    resume = {"resume_state": "WAIT_MERGE"}
    transition(StoryState.WAIT_MERGE, StoryEvent.RECOVERY_STARTED, resume, **kwargs)
    transition(StoryState.RECOVERING, StoryEvent.RECOVERY_COMPLETED, resume, **kwargs)
    active = active_merge_wait(ledger.fold())
    assert active is not None and active.fields["evidence"] == wait
    transition(StoryState.WAIT_MERGE, StoryEvent.BLOCK, {"reason": "operator_hold"}, **kwargs)
    assert active_merge_wait(ledger.fold()) is None
    resume = {"resume_state": "BLOCKED"}
    transition(StoryState.BLOCKED, StoryEvent.RECOVERY_STARTED, resume, **kwargs)
    transition(StoryState.RECOVERING, StoryEvent.RECOVERY_COMPLETED, resume, **kwargs)
    assert active_merge_wait(ledger.fold()) is None


def test_closed_unmerged_pr_blocks(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story")
    evidence = {
        "state": "CLOSED",
        "repository": "Acme/Project",
        "base_branch": "main",
        "head": "h1",
        "consumed_head": "h1",
        "merge_commit_on_base": False,
    }
    with pytest.raises(Exception, match="pr_closed_unmerged"):
        transition(
            StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, evidence, ledger=ledger, fence=1
        )


def test_research_reentry_reuses_durable_read(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story")
    ledger.append("research_basis", {"base_revision": "a" * 40}, fence=1)
    basis = ResearchBasis(ledger, runner=lambda *a, **kw: pytest.fail("repeated git read"))
    assert basis.record(tmp_path, fence=2) == "a" * 40
    assert len(ledger.fold()) == 1
    assert (
        source_revisions({"sources": [{"path": "new.py", "revision": None}], "tasks": ["task.py"]})
        == {}
    )


@pytest.mark.parametrize("code,stdout", [(1, "a" * 40), (0, "bad"), (0, None)])
def test_invalid_git_result_never_pinned(tmp_path: Path, code: int, stdout: str | None) -> None:
    ledger = StageLedger(tmp_path, "story")
    basis = ResearchBasis(
        ledger, runner=lambda argv, **kw: subprocess.CompletedProcess(argv, code, stdout)
    )
    with pytest.raises(ValueError, match="research_basis_unreadable"):
        basis.record(tmp_path, fence=1)
    assert ledger.fold() == []
