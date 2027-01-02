from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.contracts import CapacityClass, FailureClassification, WorkNode
from verdict.orchestration.runtime import NodeRun
from verdict.story_lifecycle.binding import IntakeGate
from verdict.story_lifecycle.budget import (
    BudgetExhaustedError,
    budget_fields,
    debit,
    failed_story,
    restore_budget,
)
from verdict.story_lifecycle.checkpoint import (
    CheckpointUnrestorableError,
    SupervisorState,
    checkpoint,
    restore_checkpoint,
)
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger

LIMITS = {"repair_attempts": 2, "effect_retries": 2, "supervisor_restarts": 3, "execute": 5}


class Intake:
    accepted = True

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        raise AssertionError

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        assert expected == {"seq": 1}
        if not self.accepted:
            return {"status": "newer_acceptance"}
        authorize()
        return {"status": "accepted"}


def bound(path: Path, digest: str = "abc") -> StageLedger:
    ledger = StageLedger(path, "story-1-" + digest)
    ledger.append(
        "story_bound", budget_fields(LIMITS, story_started_at=10, wall_seconds=100), fence=0
    )
    return ledger


def spend(lease: StoryLease, budget: str, **kw: Any) -> None:
    debit(
        lease,
        IntakeGate(kw.pop("intake", Intake())),
        {"seq": 1},
        budget,
        clock=lambda: kw.pop("now", 20),
        **{k: v for k, v in kw.items() if k != "now"},
    )


def node() -> NodeRun:
    return NodeRun(WorkNode("n", "test", owned_files=("a.py",), verification_command=("pytest",)))


def test_checkpoint_matches_uninterrupted_execution(tmp_path: Path) -> None:
    ledger = bound(tmp_path)
    ref = node()
    ref.attempt = 3
    ref.failures = [FailureClassification("timeout", "REROUTE", 4, "route", "detail")]
    ref.excluded_routes = {"r"}
    ref.excluded_pools = {"p"}
    ref.context_budget = 30000
    ref.repacked_routes = {"r"}
    ref.judged_failure_count = 2
    ref.last_selected_tier = 1
    ref.escalation_tier_ceiling = 0
    ref.escalation_capacity_classes = frozenset({CapacityClass.FREE})
    ref.last_rejected = ref.salvage_poisoned = True
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        checkpoint(lease, {"n": ref}, {"c"}, SupervisorState(2, 90), {"execute": 3})
    restored = node()
    ids: set[str] = set()
    supervisor = SupervisorState(0, 999)
    counts = restore_checkpoint(ledger, {"n": restored}, ids, supervisor)
    assert asdict(restored) == asdict(ref)
    assert ids == {"c"}
    assert supervisor == SupervisorState(2, 90)
    assert counts["execute"] == 3
    assert restore_budget(ledger).remaining["execute"] == 5


@pytest.mark.parametrize("extra", [False, True])
def test_legacy_checkpoint_without_rejected_tier(tmp_path: Path, extra: bool) -> None:
    ledger = bound(tmp_path)
    original = node()
    original.attempt = 2
    original.excluded_routes = {"failed"}
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        checkpoint(lease, {"n": original}, set(), SupervisorState(1, 90), {})
        fields = ledger.fold()[-1].fields
        for field in ("rejected_tier", "context_budget", "repacked_routes"):
            del fields["nodes"]["n"][field]
        if extra:
            fields["nodes"]["n"]["unexpected"] = True
        lease.append("checkpoint", fields)
    restored = node()
    if extra:
        with pytest.raises(CheckpointUnrestorableError):
            restore_checkpoint(ledger, {"n": restored}, set(), SupervisorState(0, 0))
    else:
        restore_checkpoint(ledger, {"n": restored}, set(), SupervisorState(0, 0))
        assert restored.attempt == 2
        assert restored.excluded_routes == {"failed"}
        assert restored.rejected_tier is None
        assert restored.context_budget == 0
        assert restored.repacked_routes == set()


@pytest.mark.parametrize(
    ("field", "value"),
    [("context_budget", -1), ("context_budget", True), ("repacked_routes", [""])],
)
def test_invalid_context_retry_state_is_unrestorable(
    tmp_path: Path, field: str, value: Any
) -> None:
    ledger = bound(tmp_path)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        checkpoint(lease, {"n": node()}, set(), SupervisorState(1, 90), {})
        fields = ledger.fold()[-1].fields
        fields["nodes"]["n"][field] = value
        lease.append("checkpoint", fields)
    with pytest.raises(CheckpointUnrestorableError):
        restore_checkpoint(ledger, {"n": node()}, set(), SupervisorState(0, 0))


@pytest.mark.parametrize(
    "field",
    [
        "failures",
        "excluded_routes",
        "excluded_pools",
        "judged_failure_count",
        "last_rejected",
        "salvage_poisoned",
        "processed_control_ids",
        "supervisor_restarts",
        "deadline",
        "attempt",
        "counters",
    ],
)
def test_missing_field_never_resets(tmp_path: Path, field: str) -> None:
    ledger = bound(tmp_path)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        checkpoint(lease, {"n": node()}, set(), SupervisorState(1, 90), {})
        fields = ledger.fold()[-1].fields
        del (fields if field in fields else fields["nodes"]["n"])[field]
        lease.append("checkpoint", fields)
    with pytest.raises(CheckpointUnrestorableError, match="checkpoint_unrestorable"):
        restore_checkpoint(ledger, {"n": node()}, set(), SupervisorState(0, 0))


@pytest.mark.parametrize("dispatched", [False, True])
def test_no_refund_across_crash(tmp_path: Path, dispatched: bool) -> None:
    ledger = bound(tmp_path)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        checkpoint(lease, {"n": node()}, set(), SupervisorState(0, 95), {})
        spend(lease, "execute", dispatch_id="d", node_id="n", route="r", pool="p", control_id="c")
        entry = StageLedger(tmp_path, "story-1-abc").fold()[-1]
        assert entry.kind == "debit" and entry.fence == lease.fence
        assert entry.fields["ordinal"] == entry.fields["amount"] == 1
        if dispatched:
            lease.perform_effect(lambda: (tmp_path / "sent").touch())
    restored = node()
    ids: set[str] = set()
    assert restore_checkpoint(ledger, {"n": restored}, ids, SupervisorState(0, 0))["execute"] == 1
    assert restored.attempt == 1 and restored.excluded_routes == {"r"}
    assert restored.excluded_pools == {"p"} and ids == {"c"}
    assert restore_budget(ledger).remaining["execute"] == 4


def test_resume_every_budget_and_terminal_digest(tmp_path: Path) -> None:
    ledger = bound(tmp_path)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        checkpoint(lease, {"n": node()}, set(), SupervisorState(0, 90), {})
        spend(lease, "repair_attempts", dispatch_id="r1")
        spend(lease, "effect_retries", effect_id="e")
        spend(lease, "supervisor_restarts", dispatch_id="s", amount=2)
        spend(lease, "execute", dispatch_id="d")
    assert not failed_story(ledger)
    assert restore_budget(ledger).remaining == {
        "repair_attempts": 1,
        "effect_retries": 1,
        "supervisor_restarts": 1,
        "execute": 4,
    }
    supervisor = SupervisorState(0, 999)
    restore_checkpoint(ledger, {"n": node()}, set(), supervisor)
    assert supervisor == SupervisorState(2, 90)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        spend(lease, "repair_attempts", dispatch_id="r2")
        with pytest.raises(BudgetExhaustedError, match="repair_attempts"):
            spend(lease, "repair_attempts", dispatch_id="r3")
        assert ledger.fold()[-1].fields["evidence"] == {
            "reason": "budget_exhausted",
            "budget": "repair_attempts",
        }
    before = ledger.path.read_bytes()
    assert failed_story(ledger)
    assert ledger.path.read_bytes() == before
    other = bound(tmp_path, "xyz")
    assert not failed_story(other) and restore_budget(other).remaining == LIMITS


def test_gate_refusal_and_original_deadline(tmp_path: Path) -> None:
    ledger = bound(tmp_path)
    intake = Intake()
    intake.accepted = False
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        before = ledger.path.read_bytes()
        with pytest.raises(ValueError, match="superseded"):
            spend(lease, "execute", intake=intake, dispatch_id="d")
        assert before == ledger.path.read_bytes()
    assert not failed_story(ledger)
