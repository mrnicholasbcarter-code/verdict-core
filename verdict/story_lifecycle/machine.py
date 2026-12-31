"""Typed, evidence-gated story state transitions."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageEntry, StageLedger

_PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([1-9][0-9]*)")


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


def is_pr_of(url: Any, repository: Any) -> bool:
    """True when ``url`` is a pull request of the ``owner/name`` repository."""
    match = _PR_URL.fullmatch(url) if isinstance(url, str) else None
    return (
        match is not None
        and isinstance(repository, str)
        and match[1].casefold() == repository.casefold()
    )


def _names_one_pr(evidence: Mapping[str, Any]) -> bool:
    """True when the pull request URL agrees with the repository and any number beside it."""
    url = evidence.get("pr_url")
    if not is_pr_of(url, evidence.get("repository")):
        return False
    number = evidence.get("pr_number")
    return number is None or (type(number) is int and str(url).endswith(f"/pull/{number}"))


def active_merge_wait(entries: Sequence[StageEntry]) -> StageEntry | None:
    """The merge wait the story is in now, or None.

    A takeover adds recovery transitions that resume the same wait. Any other
    later transition ends it, so an earlier wait is never returned.
    """
    for entry in reversed(entries):
        if entry.kind != "transition":
            continue
        event = entry.fields.get("event")
        if event == StoryEvent.MERGE_WAIT_STARTED.value:
            return entry
        evidence = entry.fields.get("evidence")
        if (
            event not in {StoryEvent.RECOVERY_STARTED.value, StoryEvent.RECOVERY_COMPLETED.value}
            or not isinstance(evidence, Mapping)
            or evidence.get("resume_state") != StoryState.WAIT_MERGE.value
        ):
            return None
    return None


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
        # Lease, checkpoint and observation rows do not change the current state.
        previous = ledger.fold()
        current = next((e for e in reversed(previous) if e.kind == "transition"), None)
        wait = active_merge_wait(previous)
        if current is None or current.fields.get("to") != state.value or wait is None:
            raise InvalidTransitionError("invalid_transition")
        expected_raw = wait.fields.get("evidence")
        if not isinstance(expected_raw, Mapping):
            raise InvalidTransitionError("merged_head_mismatch")
        expected: Mapping[str, Any] = expected_raw
        if (
            not expected.get("repository")
            or not expected.get("base_branch")
            or not expected.get("head")
            or not _names_one_pr(expected)
        ):
            raise InvalidTransitionError("merged_head_mismatch")
        if (
            evidence.get("state") != "MERGED"
            or not _names_one_pr(evidence)
            or evidence.get("repository") != expected.get("repository")
            or evidence.get("base_branch") != expected.get("base_branch")
            or evidence.get("head") != expected.get("head")
            or evidence.get("consumed_head") != expected.get("head")
            or evidence.get("pr_url") != expected.get("pr_url")
            or ("pr_number" in expected and evidence.get("pr_number") != expected["pr_number"])
            or not isinstance(evidence.get("merge_commit"), str)
            or not evidence["merge_commit"].strip()
            or evidence.get("merge_commit_on_base") is not True
        ):
            raise InvalidTransitionError("merged_head_mismatch")
        # An older release recorded no pull request; a verified observation supersedes that row.
        observed = next(
            (
                e
                for e in previous
                if e.seq > wait.seq and e.kind == "merge_observed" and e.fields.get("pr_url")
            ),
            None,
        )
        if observed is not None:
            if observed.fields != evidence:
                raise InvalidTransitionError("merged_head_mismatch")
        elif lease is not None:
            lease.append("merge_observed", dict(evidence))
        else:
            ledger.append("merge_observed", dict(evidence), fence=fence)
    target = item.target
    if event == StoryEvent.RECOVERY_COMPLETED:
        resume = evidence.get("resume_state")
        if resume is not None:
            try:
                restored = StoryState(str(resume))
            except ValueError as exc:
                raise InvalidTransitionError("invalid_transition") from exc
            if restored in {
                StoryState.RECOVERING,
                StoryState.MERGE,
                StoryState.DONE,
                StoryState.CANCELLED,
                StoryState.FAILED,
            }:
                raise InvalidTransitionError("invalid_transition")
            target = restored
    if event == StoryEvent.MERGE_WAIT_STARTED and (
        not evidence.get("repository")
        or not evidence.get("base_branch")
        or not evidence.get("head")
        or not _names_one_pr(evidence)
        or evidence.get("consumed_head", evidence.get("head")) != evidence.get("head")
    ):
        raise InvalidTransitionError("merged_head_mismatch")
    if not item.guard(evidence):
        raise InvalidTransitionError("invalid_transition")
    fields: dict[str, Any] = {"from": state.value, "to": target.value, "event": event.value}
    if event == StoryEvent.BLOCK:
        fields["reason"] = evidence["reason"]
        if "stage" in evidence:
            fields["stage"] = evidence["stage"]
    elif event == StoryEvent.CLEAR_BLOCK:
        fields["cleared_reason"] = evidence["reason"]
        if "replan" in evidence:
            fields["replan"] = evidence["replan"]
    elif event == StoryEvent.MERGE_OBSERVED:
        fields["merge"] = {
            k: evidence[k]
            for k in (
                "repository",
                "base_branch",
                "head",
                "consumed_head",
                "merge_commit",
                "pr_number",
                "merged_at",
            )
            if k in evidence
        }
    else:
        fields["evidence"] = dict(evidence)
    if lease is None:
        ledger.append("transition", fields, fence=fence)
    else:
        if event is StoryEvent.DESIGN_APPROVED:
            # Replan expects no work between the PLAN transition and its debit.
            # Record the evidence only after all transition guards have passed.
            from verdict.story_lifecycle.research import record_design_approval

            record_design_approval(lease, evidence)
        lease.append("transition", fields)
    return target


def block_not_installed(
    state: StoryState,
    port: object,
    *,
    ledger: StageLedger,
    fence: int,
    lease: StoryLease | None = None,
) -> StoryState:
    """Block only when the relevant stage is explicitly unwired."""
    if not isinstance(port, NotInstalled) or port.stage.lower() != state.value.lower():
        raise ValueError("stage_not_installed requires NotInstalled port")
    return transition(
        state,
        StoryEvent.BLOCK,
        {"reason": "stage_not_installed", "stage": port.stage},
        ledger=ledger,
        fence=fence,
        lease=lease,
    )


# Keep startup independent of closeout declaration validation (optional jsonschema).
CLOSEOUT_STATE = {
    "not_started": StoryState.INTAKE,
    "waiting_install": StoryState.WAIT_CONFIRMATION,
    "needs_first": StoryState.CLOSEOUT,
    "waiting_checks": StoryState.WAIT_CONFIRMATION,
    "waiting_window": StoryState.WAIT_FRESHNESS,
    "needs_fresh": StoryState.WAIT_FRESHNESS,
    "needs_draft": StoryState.CLOSEOUT,
    "draft_invalid": StoryState.BLOCKED,
    "awaiting_confirmation": StoryState.WAIT_CONFIRMATION,
    "needs_person": StoryState.BLOCKED,
    "ledger_corrupt": StoryState.FAILED,
    "refused": StoryState.BLOCKED,
    "on_main_wait_exceeded": StoryState.BLOCKED,
}
