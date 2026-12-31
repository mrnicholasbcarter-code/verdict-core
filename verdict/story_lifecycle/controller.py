"""Deterministic story-stage advancement over injected service ports."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from verdict.orchestration.runtime import NodeRun
from verdict.repository_identity import RepositoryIdentity, resolve_repository
from verdict.story_lifecycle.binding import (
    BindingStore,
    IntakeGate,
    IntakePort,
    MergeAuthority,
    bind_first_run,
    seal_run,
)
from verdict.story_lifecycle.budget import (
    DEFAULT_BUDGET_CEILINGS,
    RECOVERY_COUNTERS,
    BudgetExhaustedError,
    BudgetState,
    debit,
    exhausted_recovery,
    failed_story,
    move_debit,
    restore_budget,
    void_debit,
)
from verdict.story_lifecycle.checkpoint import (
    CheckpointUnrestorableError,
    SupervisorState,
    checkpoint,
    restore_checkpoint,
)
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageEntry, StageLedger
from verdict.story_lifecycle.machine import (
    InvalidTransitionError,
    NotInstalled,
    StoryEvent,
    StoryState,
    active_merge_wait,
    block_not_installed,
    transition,
)
from verdict.story_lifecycle.recovery import recover_takeover
from verdict.story_lifecycle.repository import repository_state_dir
from verdict.story_lifecycle.research import ResearchBasis
from verdict.story_lifecycle.size_policy import StoryPolicy


@dataclass(frozen=True, slots=True)
class StoryResult:
    state: StoryState
    story_id: str
    #: Seconds to wait before advancing again, after a provider failure that may be retried.
    retry_after: float = 0.0


@dataclass(frozen=True, slots=True)
class NodeCheckpoint:
    """Ledger-backed per-node checkpoint adapter bound to the held story lease."""

    lease: StoryLease

    def save(
        self,
        nodes: Mapping[str, NodeRun],
        processed_control_ids: set[str],
        supervisor: SupervisorState,
        counters: Mapping[str, int],
    ) -> None:
        checkpoint(self.lease, nodes, processed_control_ids, supervisor, counters)

    def restore(
        self,
        nodes: Mapping[str, NodeRun],
        processed_control_ids: set[str],
        supervisor: SupervisorState,
    ) -> dict[str, int]:
        """Restore a saved node snapshot; raises CheckpointUnrestorableError if none exists."""
        return restore_checkpoint(self.lease.ledger, nodes, processed_control_ids, supervisor)


@dataclass(frozen=True, slots=True)
class StageContext:
    """Bound inputs to an installed service. Effects must reconcile through the lease."""

    repository: Path
    identity: RepositoryIdentity
    issue: int
    story_id: str
    state: StoryState
    ledger: StageLedger
    lease: StoryLease
    research_basis: str | None
    execution_base: str | None
    budget_remaining: Mapping[str, int] = field(default_factory=dict)
    processed_control_ids: frozenset[str] = frozenset()
    supervisor_restarts: int = 0
    node_checkpoint: NodeCheckpoint | None = None
    clock: Callable[[], float] = time.time


class PreDispatchError(RuntimeError):
    """A stage refused before invoking its model or worker."""


@dataclass(frozen=True, slots=True)
class StageResult:
    """A verified service event. Return None instead when still waiting."""

    event: StoryEvent
    evidence: Mapping[str, Any] = field(default_factory=dict)
    charge_budget: bool = True
    #: A ``RECOVERY_COUNTERS`` class when a typed provider failure stopped SPECIFY.
    recovery: str = ""


StagePort = Callable[[StageContext], StageResult | None]
_STOPPED = {StoryState.BLOCKED, StoryState.CANCELLED, StoryState.FAILED, StoryState.DONE}


@dataclass(frozen=True, slots=True)
class Ports:
    """External services used by lifecycle advancement."""

    intake: IntakePort
    home: Path
    start_run: Callable[[str], Any]
    runner: Callable[..., Any] = subprocess.run
    resolver: Callable[..., RepositoryIdentity] = resolve_repository
    specify: StagePort | NotInstalled = field(default_factory=lambda: NotInstalled("specify"))
    stages: Mapping[StoryState, StagePort | NotInstalled] = field(default_factory=dict)
    merge_authority: MergeAuthority | None = None
    reconcile_run: Callable[[str], Mapping[str, Any] | None] | None = None
    budget_ceilings: Mapping[str, int] = field(
        default_factory=lambda: dict(DEFAULT_BUDGET_CEILINGS)
    )
    wall_seconds: float = 86400.0
    #: Limits for a story that is not bound yet. A bound story keeps the ones in its ledger.
    bind_policy: Callable[[Mapping[str, Any]], StoryPolicy] | None = None
    clock: Callable[[], float] = time.time

    def seal_completion(
        self,
        ledger: StageLedger,
        *,
        status: str,
        integration_commit: str,
        receipt_digest: str,
        events_digest: str,
        fence: int,
    ) -> StageEntry:
        """Seal a completed run only when its completion digests agree."""
        completed = next(
            (entry for entry in reversed(ledger.fold()) if entry.kind == "run_completed"), None
        )
        if completed is None or completed.fields.get("status") != "COMPLETE":
            raise ValueError("run_not_complete")
        for key, value in (("receipt_digest", receipt_digest), ("events_digest", events_digest)):
            recorded = completed.fields.get(key)
            if recorded is not None and recorded != value:
                raise ValueError("run_digest_mismatch")
        return cast(
            StageEntry,
            seal_run(
                ledger, status, integration_commit, receipt_digest, events_digest, fence=fence
            ),
        )

    def stage(self, state: StoryState) -> StagePort | NotInstalled:
        if state in self.stages:
            return self.stages[state]
        if state is StoryState.SPECIFY:
            return self.specify
        return NotInstalled(state.value.lower())


def advance(repository: Path, issue: int, *, ports: Ports) -> StoryResult:
    """Advance one durable stage, failing closed at the first unwired service."""
    identity = ports.resolver(repository)
    state_home = repository_state_dir(repository, home=ports.home, resolver=ports.resolver)
    intake = IntakeGate(ports.intake)
    accepted = intake.accept(identity.repository, issue)
    digest = str(accepted["content_digest"])
    story_id = f"story-{issue}-{digest[:12]}"
    ledger = StageLedger(state_home, story_id)
    # Terminal replay is read-only, including lease bookkeeping.
    state = _state(ledger.fold())
    if state is StoryState.FAILED or failed_story(ledger):
        return StoryResult(StoryState.FAILED, story_id)
    if state in _STOPPED:
        return StoryResult(state, story_id)
    policy = None
    if ports.bind_policy is not None and all(e.kind != "story_bound" for e in ledger.fold()):
        policy = ports.bind_policy(accepted)  # refuses an unusable size before any write
    run_dir = state_home.parent / "runs" / story_id
    with StoryLease.acquire(ledger, ttl_seconds=30, run_dir=run_dir) as lease:
        state = _state(ledger.fold())
        if state is StoryState.FAILED or failed_story(ledger):
            return StoryResult(StoryState.FAILED, story_id)
        if state in _STOPPED:
            return StoryResult(state, story_id)
        if lease.recovering or state is StoryState.RECOVERING:
            state = recover_takeover(state, ledger=ledger, lease=lease)
            if state in _STOPPED:
                return StoryResult(state, story_id)
        reconcile_reader = ports.reconcile_run

        def _reconcile() -> Mapping[str, Any] | None:
            assert reconcile_reader is not None
            return reconcile_reader(story_id)

        bound = bind_first_run(
            intake,
            BindingStore(state_home, identity.repository, issue, digest),
            ledger,
            repository=identity.repository,
            issue=issue,
            fence=lease.fence,
            start_run=ports.start_run,
            lease=lease,
            reconcile_run=_reconcile if reconcile_reader is not None else None,
            budget_ceilings={**ports.budget_ceilings, **(policy.ceilings if policy else {})},
            wall_seconds=policy.wall_seconds if policy else ports.wall_seconds,
            draft_limits=policy.draft.fields() if policy else None,
        )
        if bound.get("story_id") != story_id:
            raise ValueError("binding_conflict")
        entries = ledger.fold()
        failed_start = any(
            entry.kind == "outcome"
            and entry.fields.get("status") == "failed"
            and any(
                intent.kind == "intent"
                and intent.fields.get("effect_kind") == "run_start"
                and intent.fields.get("effect_id") == entry.fields.get("effect_id")
                for intent in entries
            )
            for entry in entries
        )
        if failed_start:
            state = transition(
                state,
                StoryEvent.BLOCK,
                {"reason": "run_start_failed"},
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(state, story_id)
        if state is StoryState.INTAKE:
            state = transition(
                state,
                StoryEvent.INTAKE_ACCEPTED,
                {"intake_seq": accepted["seq"], "content_digest": digest},
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(state, story_id)
        if state is StoryState.RESEARCH:
            try:
                base_revision = ResearchBasis(ledger, runner=ports.runner, lease=lease).record(
                    repository, fence=lease.fence
                )
            except ValueError as exc:
                if str(exc) != "research_basis_unreadable":
                    raise
                state = transition(
                    state,
                    StoryEvent.BLOCK,
                    {"reason": "research_basis_unreadable"},
                    ledger=ledger,
                    fence=lease.fence,
                    lease=lease,
                )
                return StoryResult(state, story_id)
            state = transition(
                state,
                StoryEvent.RESEARCH_RECORDED,
                {"base_revision": base_revision},
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(state, story_id)

        def revision(kind: str) -> str | None:
            return next((e.fields["base_revision"] for e in entries if e.kind == kind), None)

        context = StageContext(
            repository,
            identity,
            issue,
            story_id,
            state,
            ledger,
            lease,
            revision("research_basis"),
            revision("execution_base"),
            node_checkpoint=NodeCheckpoint(lease),
        )
        state = _dispatch(context, ports, entries, intake=intake, expected=accepted)
        moves = [e for e in ledger.fold() if e.kind == "debit_move"]
        infrastructure = RECOVERY_COUNTERS["infrastructure"][0]
        outages = sum(e.fields["counter"] == infrastructure for e in moves)
        retrying = (
            state is StoryState.SPECIFY
            and bool(moves)
            and moves[-1].seq > entries[-1].seq
            and moves[-1].fields["counter"] == infrastructure
        )
        return StoryResult(state, story_id, min(15.0 * outages, 60.0) if retrying else 0.0)


def clear_block(
    repository: Path, issue: int, *, reason: str, ports: Ports, replan: bool = False
) -> StoryResult:
    """Operator resume: clear BLOCKED to INTAKE with one fenced transition."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("blocked_reason_required")
    if type(replan) is not bool:
        raise ValueError("invalid_request")
    identity = ports.resolver(repository)
    state_home = repository_state_dir(repository, home=ports.home, resolver=ports.resolver)
    intake = IntakeGate(ports.intake)
    accepted = intake.accept(identity.repository, issue)
    digest = str(accepted["content_digest"])
    story_id = f"story-{issue}-{digest[:12]}"
    ledger = StageLedger(state_home, story_id, reject_symlinks=replan)
    if _state(ledger.fold()) is not StoryState.BLOCKED:
        raise ValueError("story_not_blocked")
    run_dir = state_home.parent / "runs" / story_id
    # Authorization must not take over an uncertain writer or clean up its artifacts.
    with StoryLease.acquire(ledger, ttl_seconds=30, run_dir=None if replan else run_dir) as lease:
        state = _state(ledger.fold())
        if state is not StoryState.BLOCKED:
            raise ValueError("story_not_blocked")

        def clear() -> StoryResult:
            evidence: dict[str, Any] = {"reason": reason}
            if replan:
                from verdict.story_lifecycle.replan import prove_replan

                evidence["replan"] = prove_replan(
                    lease,
                    BindingStore(state_home, identity.repository, issue, digest),
                    accepted,
                    run_dir,
                    ports.clock,
                )
            target = transition(
                state,
                StoryEvent.CLEAR_BLOCK,
                evidence,
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(target, story_id)

        if replan:
            return cast(StoryResult, intake.recheck(accepted, clear))
        return clear()


def _dispatch(
    ctx: StageContext,
    ports: Ports,
    entries: list[StageEntry],
    *,
    intake: IntakeGate,
    expected: Mapping[str, Any],
) -> StoryState:
    state, lease, ledger = ctx.state, ctx.lease, ctx.ledger

    def apply(event: StoryEvent, evidence: Mapping[str, Any]) -> StoryState:
        return transition(state, event, evidence, ledger=ledger, fence=lease.fence, lease=lease)

    def block(reason: str) -> StoryState:
        return apply(StoryEvent.BLOCK, {"reason": reason})

    def settle(event: StoryEvent, evidence: Mapping[str, Any]) -> StoryState:
        """Apply the event; a merge that does not match its wait blocks the story."""
        try:
            return apply(event, evidence)
        except InvalidTransitionError as exc:
            if str(exc) not in {"pr_closed_unmerged", "merged_head_mismatch"}:
                raise
            return block(str(exc))

    # A crash between recording the observation and advancing needs no second PR read,
    # unless an older release recorded the merge without naming its pull request.
    wait = active_merge_wait(entries) if state is StoryState.WAIT_MERGE else None
    if wait is not None:
        for entry in reversed(entries):
            if entry.seq <= wait.seq:
                break
            if entry.kind == "merge_observed" and entry.fields.get("pr_url"):
                return settle(StoryEvent.MERGE_OBSERVED, entry.fields)

    # A pinned base means this story already reached PLAN. Recheck approval
    # after clear-block, without dispatching or charging another draft.
    if state is StoryState.SPECIFY and ctx.execution_base:
        return apply(StoryEvent.DESIGN_STARTED, {"reason": "recheck_merged_design"})

    port = ports.stage(state)
    if isinstance(port, NotInstalled):
        return block_not_installed(state, port, ledger=ledger, fence=lease.fence, lease=lease)
    if state is StoryState.PLAN and not ctx.execution_base:
        try:
            base = ResearchBasis(ledger, runner=ports.runner, lease=lease).pin_execution_base(
                ctx.repository, approved=True, fence=lease.fence
            )
        except ValueError as exc:
            if str(exc) != "research_basis_unreadable":
                raise
            return block(str(exc))
        ctx = replace(ctx, execution_base=base)
    if state is StoryState.EXECUTE and not ctx.execution_base:
        return block("research_basis_unreadable")

    # Restore durable budget counters and wall deadline before taking a new debit.
    try:
        budget_state: BudgetState = restore_budget(ledger)
    except ValueError:
        return apply(StoryEvent.FAIL, {"reason": CheckpointUnrestorableError.code})

    spent_counter = exhausted_recovery(entries, budget_state)
    if state is StoryState.SPECIFY and spent_counter:
        # The last run stopped after charging the failure and before blocking.
        return block(f"recovery_exhausted:{spent_counter}")

    # Budgets always come from the persisted story_bound ceilings (budget_state.remaining),
    # never from invocation-time ports.budget_ceilings which may differ on resume.
    budget_name = "repair_attempts" if state is StoryState.CI_REPAIR else state.value.lower()
    if budget_name not in budget_state.remaining:
        return apply(StoryEvent.FAIL, {"reason": "unknown_budget", "budget": budget_name})
    next_ordinal = budget_state.ordinals.get(budget_name, 0) + 1
    dispatch_id = f"{ctx.story_id}:{budget_name}:{next_ordinal}"
    replay = None
    if state is StoryState.PLAN:
        from verdict.story_lifecycle.replan import replan_dispatch

        try:
            replay = replan_dispatch(entries, ctx.story_id)
        except (ValueError, KeyError, TypeError):
            return block("replan_not_proven")
    try:
        if replay is None:
            # Intake-gated fsynced debit lands before any dispatch; a crash never refunds it.
            debit(lease, intake, expected, budget_name, dispatch_id=dispatch_id, clock=ports.clock)
        else:
            # A resumed replacement reconciles the original dispatch, even at its cap.
            dispatch_id, _ = replay
            confirmed = intake.recheck(
                expected, lambda: replan_dispatch(ledger.fold(), ctx.story_id)
            )
            if confirmed != replay:
                return block("replan_not_proven")
            if not 0 <= ports.clock() < budget_state.deadline:
                return apply(
                    StoryEvent.FAIL, {"reason": "budget_exhausted", "budget": "wall_deadline"}
                )
    except BudgetExhaustedError:
        # debit() already appended and flushed the FAILED transition naming the budget.
        return StoryState.FAILED
    except ValueError as exc:
        if str(exc) != "unknown_budget":
            raise
        return apply(StoryEvent.FAIL, {"reason": "unknown_budget", "budget": budget_name})

    after_debit = restore_budget(ledger)
    # Control ids of unmatched (possibly crashed) debits count as processed conservatively.
    unmatched_control_ids = {
        str(entry.fields["control_id"])
        for entry in after_debit.unmatched
        if entry.fields.get("control_id")
    }
    port_ctx = replace(
        ctx,
        clock=ports.clock,
        budget_remaining=dict(after_debit.remaining),
        processed_control_ids=frozenset(unmatched_control_ids),
        supervisor_restarts=after_debit.spent.get("supervisor_restarts", 0),
        node_checkpoint=NodeCheckpoint(lease),
    )
    result = lease.perform_effect(lambda: port(port_ctx))
    if replay is None and isinstance(result, StageResult) and not result.charge_budget:
        reason = str(result.evidence.get("reason") or "pre_model_failure")
        void_debit(lease, dispatch_id=dispatch_id, reason=reason)
    recovery_left = 0
    if (
        state is StoryState.SPECIFY
        and isinstance(result, StageResult)
        and result.event is StoryEvent.BLOCK
        and result.charge_budget
        and result.recovery in RECOVERY_COUNTERS
    ):
        counter = RECOVERY_COUNTERS[result.recovery][0]
        # A story bound without counters, or with none left, keeps its original debit.
        if after_debit.remaining.get(counter, 0) > 0:
            move_debit(lease, dispatch_id=dispatch_id, counter=counter)
            recovery_left = after_debit.remaining[counter] - 1

    # Record that this dispatch returned so its debit is not an unmatched crash debit.
    if replay is None or not replay[1]:
        lease.append(
            "outcome", {"dispatch_id": dispatch_id, "status": "returned", "stage": state.value}
        )

    if result is None or recovery_left:
        return state
    event, evidence = result.event, result.evidence
    if event is StoryEvent.BLOCK and evidence.get("reason") == "stage_not_installed":
        raise InvalidTransitionError("stage_not_installed requires NotInstalled port")
    if (
        event is StoryEvent.PLAN_CREATED
        and ctx.research_basis != ctx.execution_base
        and evidence.get("design_reverified") is not True
    ):
        return block("design_drift")
    if event is StoryEvent.MERGE_OBSERVED and evidence.get("state") == "OPEN":
        return state
    if event is StoryEvent.MERGE_OBSERVED and evidence.get("state") == "CLOSED":
        return block("pr_closed_unmerged")
    return settle(event, evidence)


def _state(entries: list[StageEntry]) -> StoryState:
    for entry in reversed(entries):
        if entry.kind == "transition":
            try:
                return StoryState(str(entry.fields["to"]))
            except (KeyError, ValueError):
                return StoryState.FAILED
    return StoryState.INTAKE
