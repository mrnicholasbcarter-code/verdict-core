"""Typed, evidence-gated story state transitions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.closeout import status as closeout_status
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger


class StoryState(str, Enum):
    INTAKE = "INTAKE"
    RESEARCH = "RESEARCH"
    SPECIFY = "SPECIFY"
    WAIT_APPROVAL = "WAIT_APPROVAL"
    PLAN = "PLAN"
    EXECUTE = "EXECUTE"
    VERIFY = "VERIFY"
    DELIVER = "DELIVER"
    WAIT_CHECKS = "WAIT_CHECKS"
    CI_REPAIR = "CI_REPAIR"
    READY = "READY"
    WAIT_MERGE = "WAIT_MERGE"
    CLOSEOUT = "CLOSEOUT"
    WAIT_FRESHNESS = "WAIT_FRESHNESS"
    WAIT_CONFIRMATION = "WAIT_CONFIRMATION"
    DONE = "DONE"
    BLOCKED = "BLOCKED"
    RECOVERING = "RECOVERING"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    MERGE = "MERGE"  # reserved; never entered by this lifecycle


class StoryEvent(str, Enum):
    INTAKE_ACCEPTED = "intake_accepted"
    RESEARCH_RECORDED = "research_recorded"
    DESIGN_STARTED = "design_started"
    DESIGN_APPROVED = "design_approved"
    PLAN_CREATED = "plan_created"
    RUN_STARTED = "run_started"
    RUN_COMPLETED = "run_completed"
    VERIFICATION_PASSED = "verification_passed"
    DELIVERY_STARTED = "delivery_started"
    DELIVERY_PUBLISHED = "delivery_published"
    CHECKS_GREEN = "checks_green"
    CHECKS_FAILED = "checks_failed"
    REPAIR_COMPLETED = "repair_completed"
    READY_CONFIRMED = "ready_confirmed"
    MERGE_WAIT_STARTED = "merge_wait_started"
    MERGE_OBSERVED = "merge_observed"
    CLOSEOUT_PASSED = "closeout_passed"
    FRESHNESS_REQUIRED = "freshness_required"
    FRESHNESS_PASSED = "freshness_passed"
    CONFIRMATION_REQUIRED = "confirmation_required"
    CONFIRMED = "confirmed"
    BLOCK = "block"
    CLEAR_BLOCK = "clear_block"
    RECOVERY_STARTED = "recovery_started"
    RECOVERY_COMPLETED = "recovery_completed"
    CANCEL = "cancel"
    FAIL = "fail"


class InvalidTransitionError(ValueError):
    """The requested state/event pair is not in the transition table."""


@dataclass(frozen=True, slots=True)
class Transition:
    source: StoryState
    event: StoryEvent
    target: StoryState
    guard: Callable[[Mapping[str, Any]], bool] = lambda _evidence: True


class NotInstalled:
    """Explicit marker for an unwired lifecycle stage port."""

    def __init__(self, stage: str) -> None:
        self.stage = stage


class MergeAuthority:
    """Merge authority is disabled; external merge is only observed."""

    def authorize(self, *_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("merge_authority_disabled")


def _guarded(**required: Any) -> Callable[[Mapping[str, Any]], bool]:
    return lambda evidence: all(evidence.get(key) == value for key, value in required.items())


_TRANSITIONS = [
    (StoryState.INTAKE, StoryEvent.INTAKE_ACCEPTED, StoryState.RESEARCH),
    (StoryState.RESEARCH, StoryEvent.RESEARCH_RECORDED, StoryState.SPECIFY),
    (StoryState.SPECIFY, StoryEvent.DESIGN_STARTED, StoryState.WAIT_APPROVAL),
    (StoryState.WAIT_APPROVAL, StoryEvent.DESIGN_APPROVED, StoryState.PLAN),
    (StoryState.PLAN, StoryEvent.PLAN_CREATED, StoryState.EXECUTE),
    (StoryState.EXECUTE, StoryEvent.RUN_COMPLETED, StoryState.VERIFY),
    (StoryState.VERIFY, StoryEvent.VERIFICATION_PASSED, StoryState.DELIVER),
    (StoryState.DELIVER, StoryEvent.DELIVERY_PUBLISHED, StoryState.WAIT_CHECKS),
    (StoryState.WAIT_CHECKS, StoryEvent.CHECKS_GREEN, StoryState.READY),
    (StoryState.WAIT_CHECKS, StoryEvent.CHECKS_FAILED, StoryState.CI_REPAIR),
    (StoryState.CI_REPAIR, StoryEvent.REPAIR_COMPLETED, StoryState.WAIT_CHECKS),
    (StoryState.READY, StoryEvent.MERGE_WAIT_STARTED, StoryState.WAIT_MERGE),
    (StoryState.WAIT_MERGE, StoryEvent.MERGE_OBSERVED, StoryState.CLOSEOUT),
    (StoryState.CLOSEOUT, StoryEvent.CLOSEOUT_PASSED, StoryState.DONE),
    (StoryState.VERIFY, StoryEvent.FRESHNESS_REQUIRED, StoryState.WAIT_FRESHNESS),
    (StoryState.WAIT_FRESHNESS, StoryEvent.FRESHNESS_PASSED, StoryState.VERIFY),
    (StoryState.READY, StoryEvent.CONFIRMATION_REQUIRED, StoryState.WAIT_CONFIRMATION),
    (StoryState.WAIT_CONFIRMATION, StoryEvent.CONFIRMED, StoryState.READY),
    (StoryState.BLOCKED, StoryEvent.CLEAR_BLOCK, StoryState.INTAKE),
    (StoryState.RECOVERING, StoryEvent.RECOVERY_COMPLETED, StoryState.INTAKE),
]
for state in StoryState:
    if state not in {
        StoryState.DONE,
        StoryState.CANCELLED,
        StoryState.FAILED,
        StoryState.BLOCKED,
        StoryState.MERGE,
    }:
        _TRANSITIONS.extend(
            [
                (state, StoryEvent.BLOCK, StoryState.BLOCKED),
                (state, StoryEvent.CANCEL, StoryState.CANCELLED),
                (state, StoryEvent.FAIL, StoryState.FAILED),
            ]
        )
for state in StoryState:
    if state not in {
        StoryState.DONE,
        StoryState.CANCELLED,
        StoryState.FAILED,
        StoryState.MERGE,
        StoryState.RECOVERING,
    }:
        _TRANSITIONS.append((state, StoryEvent.RECOVERY_STARTED, StoryState.RECOVERING))

TRANSITIONS: dict[tuple[StoryState, StoryEvent], Transition] = {
    (source, event): Transition(source, event, target) for source, event, target in _TRANSITIONS
}


def transition(
    state: StoryState,
    event: StoryEvent,
    evidence: Mapping[str, Any],
    *,
    ledger: StageLedger,
    fence: int,
    lease: StoryLease | None = None,
) -> StoryState:
    """Validate a table entry and evidence before appending the transition."""
    item = TRANSITIONS.get((state, event))
    if item is None:
        raise InvalidTransitionError("invalid_transition")
    if event == StoryEvent.BLOCK and not isinstance(evidence.get("reason"), str):
        raise ValueError("blocked_reason_required")
    if event == StoryEvent.CLEAR_BLOCK and not isinstance(evidence.get("reason"), str):
        raise ValueError("blocked_reason_required")
    if event == StoryEvent.CLOSEOUT_PASSED:
        path = evidence.get("evidence")
        if (
            evidence.get("status") != "passed"
            or not isinstance(path, str)
            or not Path(path).is_file()
            or evidence.get("dod_check") is not True
        ):
            raise InvalidTransitionError("closeout_evidence_not_accepted")
    if event == StoryEvent.MERGE_OBSERVED:
        if evidence.get("state") == "CLOSED":
            raise InvalidTransitionError("pr_closed_unmerged")
        previous = ledger.fold()
        current = previous[-1].fields.get("to") if previous else None
        if current != StoryState.WAIT_MERGE.value:
            raise InvalidTransitionError("invalid_transition")
        expected_raw = next(
            (
                entry.fields.get("evidence")
                for entry in reversed(previous)
                if entry.kind == "transition"
                and entry.fields.get("event") == StoryEvent.MERGE_WAIT_STARTED.value
            ),
            None,
        )
        if not isinstance(expected_raw, Mapping):
            raise InvalidTransitionError("merged_head_mismatch")
        expected: Mapping[str, Any] = expected_raw
        if (
            not expected.get("repository")
            or not expected.get("base_branch")
            or not expected.get("head")
        ):
            raise InvalidTransitionError("merged_head_mismatch")
        if (
            evidence.get("state") != "MERGED"
            or evidence.get("repository") != expected.get("repository")
            or evidence.get("base_branch") != expected.get("base_branch")
            or evidence.get("head") != expected.get("head")
            or evidence.get("consumed_head") != expected.get("head")
            or not evidence.get("merge_commit")
            or not evidence.get("merge_commit_on_base")
        ):
            raise InvalidTransitionError("merged_head_mismatch")
    if event == StoryEvent.MERGE_WAIT_STARTED and (
        not evidence.get("repository")
        or not evidence.get("base_branch")
        or not evidence.get("head")
        or evidence.get("consumed_head", evidence.get("head")) != evidence.get("head")
    ):
        raise InvalidTransitionError("merged_head_mismatch")
    if not item.guard(evidence):
        raise InvalidTransitionError("invalid_transition")
    fields: dict[str, Any] = {"from": state.value, "to": item.target.value, "event": event.value}
    if event == StoryEvent.BLOCK:
        fields["reason"] = evidence["reason"]
        if "stage" in evidence:
            fields["stage"] = evidence["stage"]
    elif event == StoryEvent.CLEAR_BLOCK:
        fields["cleared_reason"] = evidence["reason"]
    elif event == StoryEvent.MERGE_OBSERVED:
        fields["merge"] = {
            k: evidence[k]
            for k in ("repository", "base_branch", "head", "merge_commit")
            if k in evidence
        }
    else:
        fields["evidence"] = dict(evidence)
    if lease is None:
        ledger.append("transition", fields, fence=fence)
    else:
        lease.append("transition", fields)
    return item.target


def block_not_installed(
    state: StoryState,
    port: object,
    *,
    ledger: StageLedger,
    fence: int,
    lease: StoryLease | None = None,
) -> StoryState:
    """Block only when the relevant stage is explicitly unwired."""
    if not isinstance(port, NotInstalled):
        raise ValueError("stage_not_installed requires NotInstalled port")
    return transition(
        state,
        StoryEvent.BLOCK,
        {"reason": "stage_not_installed", "stage": port.stage},
        ledger=ledger,
        fence=fence,
        lease=lease,
    )


CLOSEOUT_STATE = {
    closeout_status.NOT_STARTED: StoryState.INTAKE,
    closeout_status.WAITING_INSTALL: StoryState.WAIT_CONFIRMATION,
    closeout_status.NEEDS_FIRST: StoryState.CLOSEOUT,
    closeout_status.WAITING_CHECKS: StoryState.WAIT_CONFIRMATION,
    closeout_status.WAITING_WINDOW: StoryState.WAIT_FRESHNESS,
    closeout_status.NEEDS_FRESH: StoryState.WAIT_FRESHNESS,
    closeout_status.NEEDS_DRAFT: StoryState.CLOSEOUT,
    closeout_status.DRAFT_INVALID: StoryState.BLOCKED,
    closeout_status.AWAITING_CONFIRMATION: StoryState.WAIT_CONFIRMATION,
    closeout_status.NEEDS_PERSON: StoryState.BLOCKED,
    closeout_status.LEDGER_CORRUPT: StoryState.FAILED,
    closeout_status.REFUSED: StoryState.BLOCKED,
    closeout_status.WAIT_EXCEEDED: StoryState.BLOCKED,
}
