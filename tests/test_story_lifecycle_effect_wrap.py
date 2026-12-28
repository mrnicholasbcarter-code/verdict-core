"""Effect wrapping identity, PR reconcile negatives, and remaining readiness cases."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState


def test_pr_create_searchable_marker_finds_nothing_blocks(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-marker-miss")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 7)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[Any] = []
    result = gate.run(effect, lambda identity: sent.append(identity), lambda _identity: None)
    assert result is None
    assert sent == []
    assert ledger.fold()[-1].fields["result"]["reason"] == "effect_unconfirmed"
    lease.release()


def test_pr_create_token_file_is_not_proof_of_non_execution(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-token")
    (tmp_path / "pr-create.intent").write_text("a" * 32, encoding="ascii")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 7)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[Any] = []
    result = gate.run(effect, lambda identity: sent.append(identity), lambda _identity: None)
    assert result is None and sent == []
    lease.release()


def test_truncated_or_multiple_candidates_block(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-ambiguous")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 7)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[Any] = []
    result = gate.run(
        effect,
        lambda identity: sent.append(identity),
        lambda identity: {"identity": identity, "candidates": [{}, {}], "truncated": True},
    )
    assert result is None and sent == []
    lease.release()


def test_lookalike_head_or_marker_is_not_adopted(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-lookalike")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 7)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main", "head": "a" * 40}, "none")
    identity = gate.intent(effect)
    adopted = gate.reconcile(
        effect,
        lambda requested: {
            "identity": {**requested, "head": "b" * 40, "effect_id": "other"},
            "state": "OPEN",
        },
    )
    assert adopted is None
    assert identity["effect_id"]
    lease.release()


def test_ready_mark_and_repair_push_declare_retry_safety() -> None:
    from verdict.story_lifecycle.effects import EFFECT_RETRY_SAFETY

    assert EFFECT_RETRY_SAFETY["ready_mark"] == "state-set"
    assert EFFECT_RETRY_SAFETY["repair_push"] == "content-addressed"


def test_design_approved_records_risk_undeclared(tmp_path: Path) -> None:
    from verdict.repository_identity import RepositoryIdentity
    from verdict.story_lifecycle.controller import Ports, StageResult, advance

    class Intake:
        def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
            return {
                "status": "accepted",
                "seq": 7,
                "decision_sha256": "a" * 64,
                "content_digest": "b" * 64,
            }

        def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
            authorize()
            return {"status": "accepted"}

    def specify(ctx: Any) -> StageResult:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {})
        return StageResult(StoryEvent.DESIGN_APPROVED, {"merge_sha": "d" * 40})

    ports = Ports(
        Intake(),
        tmp_path / "home",
        lambda _s: None,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
        specify=specify,
        stages={StoryState.WAIT_APPROVAL: specify},
        runner=lambda argv, **k: __import__("subprocess").CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    repo = tmp_path / "repo"
    for _ in range(6):
        result = advance(repo, 42, ports=ports)
        if result.state is StoryState.PLAN:
            break
    identity = RepositoryIdentity(repo, "Acme", "Project")
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", result.story_id)
    approved = next(entry for entry in ledger.fold() if entry.kind == "design_approved")
    assert approved.fields["risk"] == "risk_undeclared"


def test_pre_dispatch_failure_never_invokes_sender(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-predispatch")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 3)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    # Prior unconfirmed intent with no not_dispatched proof must refuse before dispatch.
    gate.intent(effect)
    sent: list[Any] = []

    def sender(identity: dict[str, Any]) -> None:
        sent.append(identity)

    result = gate.run(effect, sender, lambda _i: None)
    assert result is None
    assert sent == []
    outcomes = [e for e in ledger.fold() if e.kind == "outcome"]
    assert outcomes and outcomes[-1].fields.get("status") == "blocked"
    assert outcomes[-1].fields.get("result", {}).get("reason") == "effect_unconfirmed"
    lease.release()


def test_sender_exception_propagates_without_completed_outcome(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-sender-exc")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 3)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    calls = 0

    def boom(_identity: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("sender-boom")

    with pytest.raises(RuntimeError, match="sender-boom"):
        gate.run(effect, boom, lambda _i: None)
    assert calls == 1
    assert not any(
        e.kind == "outcome" and e.fields.get("status") == "completed" for e in ledger.fold()
    )
    lease.release()


def test_closed_match_is_adopted(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-closed")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 3)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[Any] = []
    adopted = gate.run(
        effect,
        lambda identity: sent.append(identity),
        lambda identity: {"identity": identity, "state": "CLOSED"},
    )
    assert adopted is not None and adopted["state"] == "CLOSED"
    assert sent == []
    lease.release()
