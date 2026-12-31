"""Typed story state machine and terminal-state tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import (
    TRANSITIONS,
    InvalidTransitionError,
    StoryEvent,
    StoryState,
    transition,
)


def test_transition_with_lease_refuses_replaced_lock_without_append(tmp_path: Path) -> None:
    from verdict.story_lifecycle.lease import LockLostError, StoryLease

    ledger = StageLedger(tmp_path, "story-transition-lock-lost")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    before = ledger.path.read_bytes()
    lock_path = ledger.directory / "lock"
    lock_path.rename(ledger.directory / "lock.displaced")
    lock_path.touch()

    with pytest.raises(LockLostError):
        transition(
            StoryState.INTAKE,
            StoryEvent.INTAKE_ACCEPTED,
            {"intake_seq": 1, "content_digest": "a" * 64},
            ledger=ledger,
            fence=lease.fence,
            lease=lease,
        )

    assert ledger.path.read_bytes() == before
    with pytest.raises(LockLostError):
        lease.release()


def test_transition_table_accepts_only_registered_pairs_and_refusals_write_nothing(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story")
    for state in StoryState:
        for event in StoryEvent:
            before = ledger.path.read_bytes() if ledger.path.exists() else b""
            if (state, event) in TRANSITIONS:
                evidence = (
                    {"reason": "test"}
                    if event in {StoryEvent.BLOCK, StoryEvent.CLEAR_BLOCK}
                    else {}
                )
                if event == StoryEvent.MERGE_WAIT_STARTED:
                    evidence = {
                        "repository": "acme/repo",
                        "base_branch": "main",
                        "head": "h",
                        "pr_url": "https://github.com/acme/repo/pull/10",
                    }
                if event == StoryEvent.MERGE_OBSERVED:
                    transition(
                        StoryState.READY,
                        StoryEvent.MERGE_WAIT_STARTED,
                        {
                            "repository": "acme/repo",
                            "base_branch": "main",
                            "head": "h",
                            "pr_url": "https://github.com/acme/repo/pull/10",
                        },
                        ledger=ledger,
                        fence=1,
                    )
                    state = StoryState.WAIT_MERGE
                    evidence = {
                        "state": "MERGED",
                        "repository": "acme/repo",
                        "expected_repository": "acme/repo",
                        "base_branch": "main",
                        "expected_base_branch": "main",
                        "head": "h",
                        "expected_head": "h",
                        "consumed_head": "h",
                        "pr_url": "https://github.com/acme/repo/pull/10",
                        "merge_commit": "m",
                        "merge_commit_on_base": True,
                    }
                if event == StoryEvent.CLOSEOUT_PASSED:
                    evidence = {"status": "passed", "evidence": __file__, "dod_check": True}
                transition(state, event, evidence, ledger=ledger, fence=1)
            else:
                with pytest.raises(InvalidTransitionError, match="invalid_transition"):
                    transition(state, event, {}, ledger=ledger, fence=1)
                assert (ledger.path.read_bytes() if ledger.path.exists() else b"") == before


@pytest.mark.parametrize("pr_url", [None, "", "   ", "https://github.com/acme/repo/pull/0", 10])
def test_a_merge_wait_needs_the_url_of_a_pull_request(tmp_path: Path, pr_url: object):
    """Equal values are no identity when neither names a pull request."""
    ledger = StageLedger(tmp_path, "story")
    waited = {"repository": "acme/repo", "base_branch": "main", "head": "h", "pr_url": pr_url}
    with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
        transition(StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, waited, ledger=ledger, fence=1)
    assert not ledger.fold()
    fields = {"from": "READY", "to": "WAIT_MERGE", "event": "merge_wait_started"}
    ledger.append("transition", fields | {"evidence": waited}, fence=1)
    observed = waited | {"state": "MERGED", "consumed_head": "h", "merge_commit": "m"}
    with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
        transition(
            StoryState.WAIT_MERGE,
            StoryEvent.MERGE_OBSERVED,
            observed | {"merge_commit_on_base": True},
            ledger=ledger,
            fence=1,
        )
    assert len(ledger.fold()) == 1


_PR = "https://github.com/acme/repo/pull/10"


@pytest.mark.parametrize(
    ("changed", "accepted"),
    [
        ({}, True),
        ({"pr_number": 10}, True),
        ({"pr_url": "https://github.com/Acme/Repo/pull/10"}, True),
        ({"pr_url": "https://github.com/acme/other/pull/10"}, False),
        ({"pr_url": "https://github.com/acme/repo?x=/pull/10"}, False),
        ({"pr_url": "https://github.com/acme/repo#x/pull/10"}, False),
        ({"repository": "acme/other"}, False),
        ({"pr_number": 11}, False),
        ({"pr_number": "10"}, False),
        ({"pr_number": True, "pr_url": "https://github.com/acme/repo/pull/1"}, False),
    ],
)
@pytest.mark.parametrize("old_wait", [False, True])
def test_a_merge_names_one_pull_request(
    tmp_path: Path, changed: dict[str, object], accepted: bool, old_wait: bool
) -> None:
    """The wait and the observation repeat the same identity, so comparing them finds nothing."""
    ledger = StageLedger(tmp_path, "story")
    target = {"repository": "acme/repo", "base_branch": "main", "head": "h", "pr_url": _PR}
    target |= changed
    if old_wait:  # An older release wrote the wait without this check.
        fields = {"from": "READY", "to": "WAIT_MERGE", "event": "merge_wait_started"}
        ledger.append("transition", fields | {"evidence": target}, fence=1)
    elif accepted:
        transition(StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, target, ledger=ledger, fence=1)
    else:
        with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
            transition(
                StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, target, ledger=ledger, fence=1
            )
        assert ledger.fold() == []
        return
    merged = target | {"state": "MERGED", "consumed_head": "h", "merge_commit": "m"}
    merged["merge_commit_on_base"] = True
    if accepted:
        state = transition(
            StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, merged, ledger=ledger, fence=1
        )
        assert state is StoryState.CLOSEOUT
        return
    with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, merged, ledger=ledger, fence=1)
    assert [entry.kind for entry in ledger.fold()] == ["transition"]


def test_an_observed_merge_must_name_the_number_in_its_url(tmp_path: Path) -> None:
    """The wait recorded no number, so only the observation can disagree with itself."""
    ledger = StageLedger(tmp_path, "story")
    target = {"repository": "acme/repo", "base_branch": "main", "head": "h", "pr_url": _PR}
    transition(StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, target, ledger=ledger, fence=1)
    merged = target | {"state": "MERGED", "consumed_head": "h", "merge_commit": "m"}
    merged |= {"merge_commit_on_base": True, "pr_number": 11}
    with pytest.raises(InvalidTransitionError, match="merged_head_mismatch"):
        transition(StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, merged, ledger=ledger, fence=1)


def test_model_text_does_not_authorize_and_blocked_requires_typed_reason(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story")
    with pytest.raises(InvalidTransitionError):
        transition(
            StoryState.CLOSEOUT,
            StoryEvent.CLOSEOUT_PASSED,
            {"model_text": "done"},
            ledger=ledger,
            fence=1,
        )
    with pytest.raises(ValueError, match="blocked_reason_required"):
        transition(StoryState.INTAKE, StoryEvent.BLOCK, {}, ledger=ledger, fence=1)
    transition(
        StoryState.INTAKE, StoryEvent.BLOCK, {"reason": "intake_superseded"}, ledger=ledger, fence=1
    )
    with pytest.raises(InvalidTransitionError):
        transition(StoryState.BLOCKED, StoryEvent.RESEARCH_RECORDED, {}, ledger=ledger, fence=1)
    transition(
        StoryState.BLOCKED,
        StoryEvent.CLEAR_BLOCK,
        {"reason": "intake_superseded"},
        ledger=ledger,
        fence=1,
    )


def test_terminal_done_requires_dod_evidence(tmp_path: Path):
    ledger = StageLedger(tmp_path, "story")
    with pytest.raises(InvalidTransitionError):
        transition(
            StoryState.CLOSEOUT,
            StoryEvent.CLOSEOUT_PASSED,
            {"status": "passed"},
            ledger=ledger,
            fence=1,
        )
    ev = tmp_path / "dod.json"
    ev.write_text("{}")
    with pytest.raises(InvalidTransitionError):
        transition(
            StoryState.CLOSEOUT,
            StoryEvent.CLOSEOUT_PASSED,
            {"status": "passed", "evidence": str(ev), "dod_check": False},
            ledger=ledger,
            fence=1,
        )
    transition(
        StoryState.CLOSEOUT,
        StoryEvent.CLOSEOUT_PASSED,
        {"status": "passed", "evidence": str(ev), "dod_check": True},
        ledger=ledger,
        fence=1,
    )


def test_not_installed_only_blocks_declared_not_installed_state(tmp_path: Path):
    from verdict.story_lifecycle.machine import NotInstalled, block_not_installed

    ledger = StageLedger(tmp_path, "story")
    with pytest.raises(ValueError, match="stage_not_installed"):
        block_not_installed(StoryState.RESEARCH, object(), ledger=ledger, fence=1)
    block_not_installed(StoryState.RESEARCH, NotInstalled("research"), ledger=ledger, fence=1)


def test_closeout_status_mapping_covers_every_constant():
    from verdict.closeout import status as closeout_status
    from verdict.story_lifecycle.machine import CLOSEOUT_STATE

    constants = {
        value
        for key, value in vars(closeout_status).items()
        if key.isupper() and isinstance(value, str)
    }
    assert constants <= set(CLOSEOUT_STATE)
