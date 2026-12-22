"""Deterministic research basis and external merge observation."""

import subprocess
from pathlib import Path

import pytest

from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState, transition
from verdict.story_lifecycle.research import ResearchBasis, source_revisions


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


def test_research_basis_read_failure_blocks(tmp_path: Path):
    def fail(argv, **kwargs):
        raise OSError("no git")

    with pytest.raises(ValueError, match="research_basis_unreadable"):
        ResearchBasis(StageLedger(tmp_path, "story"), runner=fail).record(tmp_path, fence=1)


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
    invalid = {
        "state": "MERGED",
        "repository": "Acme/Project",
        "base_branch": "main",
        "head": "h2",
        "consumed_head": "h1",
        "merge_commit": "m",
        "merge_commit_on_base": True,
    }
    with pytest.raises(Exception, match="merged_head_mismatch"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, invalid, **kwargs)
    valid = {**invalid, "head": "h1", "consumed_head": "h1"}
    assert (
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, valid, **kwargs)
        == StoryState.CLOSEOUT
    )
    assert ledger.fold()[-1].fields["event"] == "merge_observed"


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
