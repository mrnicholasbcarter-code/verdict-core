"""Production-advance tests for durable story budgets and checkpoint restoration."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.binding import IntakeGate
from verdict.story_lifecycle.budget import (
    BudgetExhaustedError,
    debit,
    failed_story,
    fold_budget,
    restore_budget,
)
from verdict.story_lifecycle.checkpoint import (
    CheckpointUnrestorableError,
    SupervisorState,
    restore_checkpoint,
)
from verdict.story_lifecycle.controller import Ports, StageContext, StageResult, advance
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageEntry, StageLedger
from verdict.story_lifecycle.machine import TRANSITIONS, StoryEvent, StoryState, transition

REPOSITORY = "Acme/Project"
DIGEST = "b" * 64
STORY_ID = "story-42-" + "b" * 12


class FakeIntake:
    def __init__(self, *, digest: str = DIGEST) -> None:
        self.digest = digest
        self.refuse_recheck = False

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        assert repository == REPOSITORY
        assert issue == 42
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": self.digest,
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        if self.refuse_recheck:
            return {"status": "newer_acceptance"}
        authorize()
        return {"status": "accepted"}


@dataclass
class Harness:
    root: Path
    home: Path
    repo: Path
    intake: FakeIntake
    ledger: StageLedger
    clock_value: list[float]

    def ports(self, **kw: Any) -> Ports:
        clock_value = self.clock_value

        def default_clock() -> float:
            return clock_value[0]

        kw.setdefault("intake", self.intake)
        kw.setdefault("home", self.home)
        kw.setdefault("start_run", lambda _run_id: None)
        kw.setdefault(
            "runner",
            lambda argv, **k: subprocess.CompletedProcess(
                argv, 0, stdout="c" * 40 + "\n", stderr=""
            ),
        )
        kw.setdefault("resolver", lambda root: RepositoryIdentity(root, "Acme", "Project"))
        kw.setdefault("clock", default_clock)
        return Ports(**kw)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    root = tmp_path / "state"
    repo = tmp_path / "repo"
    repo.mkdir()
    (root / "home").mkdir(parents=True)
    identity = RepositoryIdentity(repo, "Acme", "Project")
    ledger = StageLedger(root / "home" / "repos" / identity.key / "lifecycle", STORY_ID)
    return Harness(root, root / "home", repo, FakeIntake(), ledger, [1_000.0])


def seed_state(ledger: StageLedger, target: StoryState, start: StoryState | None = None) -> None:
    """Append real transition-table entries at the ledger's current fence (1 when fresh)."""
    entries = ledger.fold()
    if start is None:
        start = StoryState.INTAKE
        for entry in reversed(entries):
            if entry.kind == "transition":
                start = StoryState(str(entry.fields["to"]))
                break
    if target is start:
        return
    skip_events = {
        StoryEvent.BLOCK,
        StoryEvent.CANCEL,
        StoryEvent.FAIL,
        StoryEvent.CLOSEOUT_PASSED,
        StoryEvent.MERGE_OBSERVED,
        StoryEvent.MERGE_WAIT_STARTED,
        StoryEvent.CLEAR_BLOCK,
    }
    skip_states = {
        StoryState.BLOCKED,
        StoryState.CANCELLED,
        StoryState.FAILED,
        StoryState.MERGE,
        StoryState.RECOVERING,
    }
    # Breadth-first search over the typed table for a guard-clean path.
    from collections import deque

    queue: deque[tuple[StoryState, list[StoryEvent]]] = deque([(start, [])])
    seen = {start}
    path: list[StoryEvent] | None = None
    while queue and path is None:
        state, prefix = queue.popleft()
        for (src, event), tr in TRANSITIONS.items():
            if src is not state or event in skip_events or tr.target in skip_states:
                continue
            if tr.target is target:
                path = [*prefix, event]
                break
            if tr.target not in seen:
                seen.add(tr.target)
                queue.append((tr.target, [*prefix, event]))
    assert path is not None, f"no clean seed path to {target}"
    state = start
    fence = entries[-1].fence if entries else 1
    for event in path:
        state = transition(state, event, {}, ledger=ledger, fence=fence)


def debits(ledger: StageLedger) -> list[StageEntry]:
    return [e for e in ledger.fold() if e.kind == "debit"]


def last_transition(ledger: StageLedger) -> StageEntry:
    return next(e for e in reversed(ledger.fold()) if e.kind == "transition")


def test_story_bound_pins_wall_deadline_and_resume_never_moves_it(harness: Harness) -> None:
    calls: list[StageContext] = []

    def stage(ctx: StageContext) -> None:
        calls.append(ctx)
        return None

    seed_state(harness.ledger, StoryState.SPECIFY)
    first = advance(harness.repo, 42, ports=harness.ports(wall_seconds=12345.0, specify=stage))
    assert first.state is StoryState.SPECIFY
    bound_entry = next(e for e in harness.ledger.fold() if e.kind == "story_bound")
    binding_path = next(
        (harness.home / "repos").glob(f"*/lifecycle/bindings/42/{DIGEST}/binding.json")
    )
    stored = json.loads(binding_path.read_text(encoding="utf-8"))
    expected_start = datetime.fromisoformat(stored["created_at"].replace("Z", "+00:00")).timestamp()
    assert bound_entry.fields["story_started_at"] == pytest.approx(expected_start)
    assert bound_entry.fields["wall_seconds"] == 12345.0
    state1 = restore_budget(harness.ledger)
    assert state1.deadline == pytest.approx(expected_start + 12345.0)

    harness.clock_value[0] += 500.0
    resumed = advance(harness.repo, 42, ports=harness.ports(wall_seconds=99999.0, specify=stage))
    assert resumed.story_id == first.story_id
    assert restore_budget(harness.ledger).deadline == pytest.approx(state1.deadline)
    assert len(calls) == 2


def test_wall_deadline_exhaustion_ends_failed_naming_budget(harness: Harness) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)
    calls: list[str] = []
    # Drive once with a small wall budget, then push clock past deadline on resume.
    first = advance(
        harness.repo,
        42,
        ports=harness.ports(
            budget_ceilings={"specify": 5},
            wall_seconds=10.0,
            specify=lambda _ctx: calls.append("first") or None,
        ),
    )
    assert first.state is StoryState.SPECIFY
    assert len(calls) == 1
    # Advance clock beyond fixed wall deadline (binding.created_at + 10).
    story_bound_at = restore_budget(harness.ledger)
    harness.clock_value[0] = story_bound_at.deadline + 100.0
    second = advance(
        harness.repo,
        42,
        ports=harness.ports(
            budget_ceilings={"specify": 5},
            wall_seconds=10.0,
            specify=lambda _ctx: calls.append("second") or None,
        ),
    )
    assert second.state is StoryState.FAILED
    assert calls == ["first"]
    transition_entry = last_transition(harness.ledger)
    assert transition_entry.fields["to"] == StoryState.FAILED.value
    assert transition_entry.fields["evidence"] == {
        "reason": "budget_exhausted",
        "budget": "wall_deadline",
    }


def test_debit_fsynced_before_dispatch_and_matched_by_outcome_and_checkpoint(
    harness: Harness,
) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)
    observed: list[tuple[int, str, int]] = []

    def stage(ctx: StageContext) -> None:
        # The debit must already be durable in the ledger while dispatch is running.
        current_debits = debits(harness.ledger)
        assert len(current_debits) == 1
        entry = current_debits[0]
        assert entry.fields["budget"] == "specify"
        assert entry.fields["amount"] == 1
        assert entry.fields["ordinal"] == 1
        assert entry.fence > 0
        observed.append(
            (len(current_debits), str(entry.fields["dispatch_id"]), ctx.supervisor_restarts)
        )
        assert ctx.budget_remaining["specify"] == 2  # default ceiling 3 minus 1
        return StageResult(StoryEvent.DESIGN_STARTED, {})

    result = advance(harness.repo, 42, ports=harness.ports(specify=stage))
    assert result.state is StoryState.WAIT_APPROVAL
    assert observed[0][0] == 1 and observed[0][2] == 0
    entries = harness.ledger.fold()
    dispatch_id = observed[0][1]
    outcomes = [
        e for e in entries if e.kind == "outcome" and e.fields.get("dispatch_id") == dispatch_id
    ]
    assert len(outcomes) == 1
    debit_seq = debits(harness.ledger)[0].seq
    outcome_seq = outcomes[0].seq
    transition_seq = last_transition(harness.ledger).seq
    assert debit_seq < outcome_seq < transition_seq
    budget_state = fold_budget(entries)
    assert budget_state.spent["specify"] == 1
    assert budget_state.remaining["specify"] == 2
    assert budget_state.unmatched == ()


class SimulatedCrash(BaseException):
    pass


def test_crash_after_debit_no_refund_and_no_extra_attempt_after_restart(harness: Harness) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)
    attempts: list[str] = []

    def crashing_port(_ctx: StageContext) -> None:
        # Debit is already durable; simulate a kill before the port does anything.
        assert len(debits(harness.ledger)) == 1
        raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        advance(
            harness.repo,
            42,
            ports=harness.ports(
                budget_ceilings={"specify": 1}, wall_seconds=3600.0, specify=crashing_port
            ),
        )
    assert len(debits(harness.ledger)) == 1
    assert restore_budget(harness.ledger).remaining["specify"] == 0
    assert failed_story(harness.ledger) is False

    # New invocation (restart): budget is still spent, no second attempt is dispatched.
    second = advance(
        harness.repo,
        42,
        ports=harness.ports(
            budget_ceilings={"specify": 1},
            wall_seconds=3600.0,
            specify=lambda _ctx: attempts.append("retry") or None,
        ),
    )
    assert second.state is StoryState.FAILED
    assert attempts == []
    assert last_transition(harness.ledger).fields["evidence"] == {
        "reason": "budget_exhausted",
        "budget": "specify",
    }


def test_two_repair_attempts_across_restarts_no_third_and_failed_digest_untouched(
    harness: Harness,
) -> None:
    seed_state(harness.ledger, StoryState.CI_REPAIR)
    calls: list[int] = []

    def repair_port(_ctx: StageContext) -> None:
        calls.append(len(calls) + 1)
        return None  # Repair still pending; state stays CI_REPAIR.

    for expected_call in (1, 2):
        res = advance(
            harness.repo, 42, ports=harness.ports(stages={StoryState.CI_REPAIR: repair_port})
        )
        assert res.state is StoryState.CI_REPAIR
        assert calls == list(range(1, expected_call + 1))

    folded = restore_budget(harness.ledger)
    assert folded.spent["repair_attempts"] == 2
    assert folded.remaining["repair_attempts"] == 0

    third = advance(
        harness.repo, 42, ports=harness.ports(stages={StoryState.CI_REPAIR: repair_port})
    )
    assert third.state is StoryState.FAILED
    assert calls == [1, 2]  # No third attempt ever dispatched.
    assert last_transition(harness.ledger).fields["evidence"] == {
        "reason": "budget_exhausted",
        "budget": "repair_attempts",
    }
    assert failed_story(harness.ledger)

    # FAILED is terminal for this digest: repeated runs change zero bytes (not even lease entries).
    before_bytes = harness.ledger.path.read_bytes()
    fourth = advance(
        harness.repo, 42, ports=harness.ports(stages={StoryState.CI_REPAIR: repair_port})
    )
    assert fourth.state is StoryState.FAILED
    assert harness.ledger.path.read_bytes() == before_bytes
    assert calls == [1, 2]

    # A new issue content digest starts a distinct story with fresh budgets.
    harness.intake.digest = "e" * 64
    fresh = advance(
        harness.repo, 42, ports=harness.ports(stages={StoryState.CI_REPAIR: repair_port})
    )
    assert fresh.story_id != third.story_id
    new_ledger = StageLedger(harness.ledger.directory.parent.parent, fresh.story_id)
    assert not failed_story(new_ledger)
    assert restore_budget(new_ledger).remaining["repair_attempts"] == 2


def test_node_checkpoint_roundtrip_survives_controller_budget_writes(harness: Harness) -> None:
    from verdict.orchestration.contracts import FailureClassification, WorkNode
    from verdict.orchestration.runtime import NodeRun

    seed_state(harness.ledger, StoryState.SPECIFY)
    seen: list[tuple[int, set[str], float]] = []

    def node_run() -> NodeRun:
        return NodeRun(
            WorkNode("n", "test", owned_files=("a.py",), verification_command=("pytest",))
        )

    def stage(ctx: StageContext) -> None:
        assert ctx.node_checkpoint is not None
        nodes = {"n": node_run()}
        prior = [e for e in harness.ledger.fold() if e.kind == "checkpoint"]
        if prior:
            ids: set[str] = set()
            sup = SupervisorState(0, 0.0)
            ctx.node_checkpoint.restore(nodes, ids, sup)
            seen.append((nodes["n"].attempt, ids, sup.deadline))
            assert nodes["n"].excluded_routes == {"r-crashed"}
            return None
        nodes["n"].attempt = 2
        nodes["n"].failures = [FailureClassification("timeout", "REROUTE", 4, "route", "detail")]
        nodes["n"].excluded_routes = {"r-crashed"}
        ctx.node_checkpoint.save(nodes, {"ctrl-1"}, SupervisorState(1, 1234.5), {"execute": 2})
        return None

    first = advance(harness.repo, 42, ports=harness.ports(specify=stage))
    assert first.state is StoryState.SPECIFY
    # Controller appends another debit/outcome pair before the second stage port call;
    # its checkpoint entry is never replaced by an empty-nodes controller snapshot.
    second = advance(harness.repo, 42, ports=harness.ports(specify=stage))
    assert second.state is StoryState.SPECIFY
    assert seen == [(2, {"ctrl-1"}, 1234.5)]
    assert restore_budget(harness.ledger).spent["specify"] == 2


def test_node_checkpoint_unrestorable_fails_closed_without_partial_mutation(
    harness: Harness,
) -> None:
    from verdict.orchestration.contracts import WorkNode
    from verdict.orchestration.runtime import NodeRun

    seed_state(harness.ledger, StoryState.SPECIFY)
    errors: list[str] = []
    attempts_after: list[int] = []

    def node_run() -> NodeRun:
        return NodeRun(
            WorkNode("n", "test", owned_files=("a.py",), verification_command=("pytest",))
        )

    def stage(ctx: StageContext) -> None:
        assert ctx.node_checkpoint is not None
        nodes = {"n": node_run()}
        prior = [e for e in harness.ledger.fold() if e.kind == "checkpoint"]
        if not prior:
            nodes["n"].attempt = 3
            ctx.node_checkpoint.save(nodes, set(), SupervisorState(0, 50.0), {})
            return None
        ids: set[str] = set()
        sup = SupervisorState(0, 0.0)
        try:
            ctx.node_checkpoint.restore(nodes, ids, sup)
        except CheckpointUnrestorableError as exc:
            errors.append(exc.code)
            attempts_after.append(nodes["n"].attempt)  # atomic: untouched on failure
            return None
        raise AssertionError("corrupt checkpoint must not restore")

    assert advance(harness.repo, 42, ports=harness.ports(specify=stage)).state is StoryState.SPECIFY
    good = next(e for e in harness.ledger.fold() if e.kind == "checkpoint").fields
    bad = {k: v for k, v in good.items() if k != "deadline"}
    harness.ledger.append("checkpoint", bad, fence=harness.ledger.fold()[-1].fence)
    assert advance(harness.repo, 42, ports=harness.ports(specify=stage)).state is StoryState.SPECIFY
    assert errors == ["checkpoint_unrestorable"]
    assert attempts_after == [0]  # No partial field applied before failing closed.


def test_intake_gate_refusal_prevents_debit_and_dispatch(harness: Harness) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)
    # Bind first while intake is healthy (at SPECIFY advance still binds run_start).
    bound_once = advance(harness.repo, 42, ports=harness.ports(specify=lambda _ctx: None))
    assert bound_once.state is StoryState.SPECIFY
    harness.intake.refuse_recheck = True
    before_entries = harness.ledger.fold()
    with pytest.raises(ValueError, match="intake_superseded"):
        advance(
            harness.repo,
            42,
            ports=harness.ports(specify=lambda _ctx: pytest.fail("must not dispatch")),
        )
    after_entries = harness.ledger.fold()
    added = [e for e in after_entries if e.seq > len(before_entries)]
    # Only lease bookkeeping may be appended when intake supersession refuses before debit.
    assert added and all(e.kind == "lease" for e in added)
    assert [e.kind for e in after_entries[: len(before_entries)]] == [
        e.kind for e in before_entries
    ]
    assert len(debits(harness.ledger)) == 1  # Only the healthy run's debit exists.


def test_supervisor_restarts_budget_exhaustion_and_checkpoint_max(harness: Harness) -> None:
    ledger = harness.ledger
    ledger.append(
        "story_bound",
        {
            "self_digest": "d" * 64,
            "ceilings": {"supervisor_restarts": 2, "execute": 4},
            "story_started_at": 10.0,
            "wall_seconds": 100.0,
        },
        fence=0,
    )
    clock = [20.0]
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        gate = IntakeGate(FakeIntake())
        debit(
            lease,
            gate,
            {"seq": 7, "decision_sha256": "a" * 64},
            "supervisor_restarts",
            amount=2,
            dispatch_id="sup-1",
            clock=lambda: clock[0],
        )
        from verdict.story_lifecycle.checkpoint import checkpoint

        checkpoint(lease, {}, set(), SupervisorState(1, 90), {})
    # Restored restart count is max(checkpoint=1, debit-derived=2) = 2, not reset to 0 or 1.
    supervisor = SupervisorState(0, 999)
    restore_checkpoint(ledger, {}, set(), supervisor)
    assert supervisor.restart_count == 2

    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        with pytest.raises(BudgetExhaustedError) as excinfo:
            debit(
                lease,
                IntakeGate(FakeIntake()),
                {"seq": 7, "decision_sha256": "a" * 64},
                "supervisor_restarts",
                dispatch_id="sup-2",
                clock=lambda: clock[0],
            )
        assert excinfo.value.budget == "supervisor_restarts"


def test_malformed_debit_and_legacy_story_bound_fail_closed(harness: Harness) -> None:
    legacy = StageLedger(harness.ledger.directory.parent, "story-42-legacy0000")
    legacy.append("story_bound", {"self_digest": "f" * 64}, fence=0)
    with pytest.raises(ValueError, match="story_budget_missing"):
        restore_budget(legacy)

    ledger = harness.ledger
    ledger.append(
        "story_bound",
        {
            "self_digest": "d" * 64,
            "ceilings": {"execute": 2},
            "story_started_at": 10.0,
            "wall_seconds": 100.0,
        },
        fence=0,
    )
    # Append a debit missing required keys (missing node_id/fence-less payload corruption).
    ledger.append(
        "debit", {"budget": "execute", "amount": 1, "ordinal": 1, "dispatch_id": "d1"}, fence=1
    )
    with pytest.raises(ValueError, match="invalid_debit"):
        restore_budget(ledger)


def test_resume_uses_persisted_ceilings_even_when_ports_omit_budget(harness: Harness) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)
    calls: list[str] = []

    first = advance(
        harness.repo,
        42,
        ports=harness.ports(
            budget_ceilings={"specify": 5},
            wall_seconds=3600.0,
            specify=lambda ctx: calls.append("a") or None,
        ),
    )
    assert first.state is StoryState.SPECIFY
    assert restore_budget(harness.ledger).spent["specify"] == 1

    # Invocation-time ports carry a different narrower mapping omitting 'specify';
    # resume MUST use the persisted story_bound ceilings and still dispatch.
    seen_remaining: list[int] = []

    def second_port(ctx: StageContext) -> None:
        seen_remaining.append(ctx.budget_remaining["specify"])
        return None

    second = advance(
        harness.repo,
        42,
        ports=harness.ports(budget_ceilings={"plan": 1}, wall_seconds=10.0, specify=second_port),
    )
    assert second.state is StoryState.SPECIFY  # Never BLOCKED unknown_budget.
    assert seen_remaining == [3]  # Recorded ceiling 5 minus 2 spent, not invocation ceiling.
    assert restore_budget(harness.ledger).remaining["specify"] == 3


def test_stage_missing_from_persisted_ceilings_fails_closed_failed_not_wedge(
    harness: Harness,
) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)
    # Bind story_bound with subset ceilings containing ONLY specify.
    bound = advance(
        harness.repo,
        42,
        ports=harness.ports(
            budget_ceilings={"specify": 5}, wall_seconds=3600.0, specify=lambda _ctx: None
        ),
    )
    assert bound.state is StoryState.SPECIFY
    # Move story to CI_REPAIR whose budget ('repair_attempts') is absent from persisted ceilings.
    seed_state(harness.ledger, StoryState.CI_REPAIR, start=StoryState.SPECIFY)

    calls: list[str] = []
    # Default Ports budget_ceilings DOES include repair_attempts (old code passed pre-check
    # and then died on uncaught ValueError('unknown_budget') from debit()).
    res = advance(
        harness.repo,
        42,
        ports=harness.ports(stages={StoryState.CI_REPAIR: lambda _c: calls.append("ran") or None}),
    )
    assert res.state is StoryState.FAILED
    assert calls == []
    assert last_transition(harness.ledger).fields["evidence"] == {
        "reason": "unknown_budget",
        "budget": "repair_attempts",
    }
    before = harness.ledger.path.read_bytes()
    again = advance(
        harness.repo, 42, ports=harness.ports(stages={StoryState.CI_REPAIR: lambda _c: None})
    )
    assert again.state is StoryState.FAILED
    assert harness.ledger.path.read_bytes() == before


def test_shared_effect_id_one_outcome_leaves_one_unmatched_debit_and_exclusions(
    harness: Harness,
) -> None:
    from verdict.orchestration.contracts import WorkNode
    from verdict.orchestration.runtime import NodeRun
    from verdict.story_lifecycle.checkpoint import checkpoint

    ledger = harness.ledger
    ledger.append(
        "story_bound",
        {
            "self_digest": "d" * 64,
            "ceilings": {"effect_retries": 5},
            "story_started_at": 10.0,
            "wall_seconds": 100.0,
        },
        fence=0,
    )
    gate = IntakeGate(FakeIntake())
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        n = NodeRun(WorkNode("n", "test", owned_files=("a.py",), verification_command=("pytest",)))
        checkpoint(lease, {"n": n}, set(), SupervisorState(0, 90.0), {})
        for route, cid in (("r-first", "c-first"), ("r-second", "c-second")):
            debit(
                lease,
                gate,
                {"seq": 7, "decision_sha256": "a" * 64},
                "effect_retries",
                effect_id="shared-effect-id",
                node_id="n",
                route=route,
                pool="pool-1",
                control_id=cid,
                clock=lambda: 20.0,
            )
        # Only ONE outcome arrives for the shared effect id (the other attempt's outcome lost to crash).
        lease.append("outcome", {"effect_id": "shared-effect-id", "status": "ok"})

    state = restore_budget(ledger)
    assert state.spent["effect_retries"] == 2
    assert state.remaining["effect_retries"] == 3
    assert len(state.unmatched) == 1  # Never 0 when only one outcome exists for two debits.
    unmatched = state.unmatched[0].fields
    # FIFO pairing matches debit 1 to the outcome and leaves debit 2 unmatched.
    assert unmatched["route"] == "r-second"

    restored_node = NodeRun(
        WorkNode("n", "test", owned_files=("a.py",), verification_command=("pytest",))
    )
    ids: set[str] = set()
    restore_checkpoint(ledger, {"n": restored_node}, ids, SupervisorState(0, 0.0))
    assert restored_node.excluded_routes == {"r-second"}
    assert "r-first" not in restored_node.excluded_routes
    assert "c-second" in ids and "c-first" not in ids


def test_pre_model_failure_voids_debit(harness: Harness) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)

    def route_failure(_ctx: StageContext) -> StageResult:
        return StageResult(
            StoryEvent.BLOCK,
            {
                "reason": "route_unavailable:no_non_metered_frontier",
                "draft_status": "route_unavailable",
            },
            charge_budget=False,
        )

    blocked = advance(harness.repo, 42, ports=harness.ports(specify=route_failure))
    assert blocked.state is StoryState.BLOCKED
    entries = harness.ledger.fold()
    voids = [e for e in entries if e.kind == "debit_void"]
    assert len(voids) == 1
    assert voids[0].fields["reason"] == "route_unavailable:no_non_metered_frontier"
    folded = fold_budget(entries)
    assert folded.spent["specify"] == 0
    assert folded.remaining["specify"] == 3
    assert folded.unmatched == ()
    assert restore_budget(harness.ledger) == folded


def test_genuine_model_failure_consumes_one(harness: Harness) -> None:
    seed_state(harness.ledger, StoryState.SPECIFY)

    def model_failure(_ctx: StageContext) -> StageResult:
        return StageResult(
            StoryEvent.BLOCK,
            {"reason": "shape_invalid:draft rejected", "draft_status": "shape_invalid"},
        )

    failed = advance(harness.repo, 42, ports=harness.ports(specify=model_failure))
    assert failed.state is StoryState.BLOCKED
    folded = restore_budget(harness.ledger)
    assert folded.spent["specify"] == 1
    assert folded.remaining["specify"] == 2
    assert folded.unmatched == ()
    assert not [e for e in harness.ledger.fold() if e.kind == "debit_void"]


def test_pre_dispatch_missing_deps_port_consumes_zero_budget(harness: Harness) -> None:
    from verdict.orchestration import spec_draft as sd

    seed_state(harness.ledger, StoryState.SPECIFY)
    port = sd._make_specify_draft_port(home=harness.home, deps={"draft_call": object()})
    res = advance(harness.repo, 42, ports=harness.ports(specify=port))
    assert res.state is StoryState.BLOCKED
    folded = restore_budget(harness.ledger)
    assert folded.spent["specify"] == 0
    assert folded.remaining["specify"] == 3


def test_boundary_port_pre_model_failure_voids_debit(harness: Harness) -> None:
    from verdict.orchestration import spec_draft as sd

    seed_state(harness.ledger, StoryState.SPECIFY)
    port = sd.make_specify_boundary_port(home=harness.home, verifier=lambda *a, **k: None)
    res = advance(harness.repo, 42, ports=harness.ports(specify=port))
    assert res.state is StoryState.BLOCKED
    assert any(
        e.kind == "debit_void" and "intake_unverified" in str(e.fields["reason"])
        for e in harness.ledger.fold()
    )
    folded = restore_budget(harness.ledger)
    assert folded.spent["specify"] == 0
    assert folded.remaining["specify"] == 3


def test_execution_reentry_rechecks_design_without_redrafting(harness: Harness) -> None:
    from verdict.story_lifecycle.controller import clear_block

    harness.ledger.append("research_basis", {"base_revision": "c" * 40}, fence=1)
    approved = False
    seed_state(harness.ledger, StoryState.PLAN)
    ports = harness.ports(
        stages={
            StoryState.PLAN: lambda ctx: StageResult(
                StoryEvent.PLAN_CREATED, {"design_reverified": True}
            ),
            StoryState.EXECUTE: lambda ctx: StageResult(
                StoryEvent.BLOCK, {"reason": "execute_unavailable"}, charge_budget=False
            ),
            StoryState.WAIT_APPROVAL: lambda ctx: (
                StageResult(StoryEvent.DESIGN_APPROVED, {}) if approved else None
            ),
        },
        specify=lambda ctx: pytest.fail("must not draft again"),
    )
    assert advance(harness.repo, 42, ports=ports).state is StoryState.EXECUTE
    assert advance(harness.repo, 42, ports=ports).state is StoryState.BLOCKED
    clear_block(harness.repo, 42, reason="selector recovered", ports=ports)
    for expected in (
        StoryState.RESEARCH,
        StoryState.SPECIFY,
        StoryState.WAIT_APPROVAL,
        StoryState.WAIT_APPROVAL,
    ):
        assert advance(harness.repo, 42, ports=ports).state is expected
    assert restore_budget(harness.ledger).spent.get("specify", 0) == 0
    approved = True
    assert advance(harness.repo, 42, ports=ports).state is StoryState.PLAN
    assert advance(harness.repo, 42, ports=ports).state is StoryState.EXECUTE
    assert sum(e.kind == "execution_base" for e in harness.ledger.fold()) == 1
