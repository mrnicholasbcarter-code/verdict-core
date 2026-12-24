from __future__ import annotations

from pathlib import Path

from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger


def test_effect_gate_persists_identity_and_adopts_exact_read_only_match(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-effect")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 42)
    effect = Effect(
        "SPECIFY",
        "design_pr",
        "feature-branch",
        0,
        {"branch": "feature-branch", "base": "main"},
        "none",
    )
    identity = gate.intent(effect)
    seen: list[dict[str, object]] = []

    def read(requested: dict[str, object]) -> dict[str, object]:
        seen.append(requested)
        return {"identity": requested, "state": "CLOSED"}

    adopted = gate.reconcile(effect, read)
    assert adopted == {"identity": identity, "state": "CLOSED"}
    assert seen == [identity]
    entry = ledger.fold()[-1]
    assert entry.kind == "intent"
    assert entry.fields["identity"] == identity
    lease.release()


def test_effect_ids_are_deterministic_and_differ_by_ordinal(tmp_path: Path) -> None:
    lease = StoryLease.acquire(StageLedger(tmp_path, "story-effect-id"), ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 42)
    common = {"stage": "DELIVER", "kind": "publish", "target": "branch", "identity": {}}
    assert gate.effect_id(Effect(**common, ordinal=0)) == gate.effect_id(
        Effect(**common, ordinal=0)
    )
    assert gate.effect_id(Effect(**common, ordinal=0)) != gate.effect_id(
        Effect(**common, ordinal=1)
    )
    lease.release()


def test_effect_classes_declare_design_retry_safety(tmp_path: Path) -> None:
    from verdict.story_lifecycle.effects import EFFECT_RETRY_SAFETY

    assert EFFECT_RETRY_SAFETY == {
        "design_pr": "none",
        "run_start": "local-proven-by-death",
        "deliver_publish": "none",
        "ready_mark": "state-set",
        "repair_push": "content-addressed",
    }


def test_pr_create_missing_positive_proof_never_calls_sender(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-pr-negative")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 7)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[dict[str, object]] = []
    result = gate.run(
        effect, lambda identity: sent.append(identity), lambda _identity: None, retry_proof=True
    )
    assert result is None
    assert sent == []
    assert ledger.fold()[-1].fields["result"]["reason"] == "effect_unconfirmed"
    lease.release()


def test_pr_create_retries_only_verified_not_dispatched_after_revocation(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-pr-positive")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 8)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    gate.not_dispatched(effect, previous_writer_dead=True, revoke_verified=True)
    sent: list[dict[str, object]] = []
    result = gate.run(
        effect, lambda identity: sent.append(identity) or "created", lambda _identity: None
    )
    assert result == "created"
    assert len(sent) == 1
    assert sent[0]["effect_id"] == gate.effect_id(effect)
    intents = [entry for entry in ledger.fold() if entry.kind == "intent"]
    assert len(intents) == 2
    assert intents[0].fields["effect_id"] == intents[1].fields["effect_id"]
    lease.release()


def test_pr_reconcile_failure_blocks_without_dispatch(tmp_path: Path) -> None:
    lease = StoryLease.acquire(StageLedger(tmp_path, "story-pr-read-failure"), ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 10)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[dict[str, object]] = []

    def failed_read(_identity: dict[str, object]) -> dict[str, object] | None:
        raise OSError("read unavailable")

    result = gate.run(effect, lambda identity: sent.append(identity), failed_read)
    assert result is None
    assert sent == []
    assert lease.ledger.fold()[-1].fields["result"]["reason"] == "effect_unconfirmed"
    lease.release()


def test_pr_reconcile_states_are_read_only_and_keep_effect_marker(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-pr-states")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 9)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    gate.intent(effect)
    for state in ("OPEN", "MERGED", "CLOSED"):
        calls: list[dict[str, object]] = []
        identity = gate.reconcile(
            effect,
            lambda requested, sink=calls, st=state: (
                sink.append(requested) or {"identity": requested, "state": st}
            ),
        )
        assert identity is not None and identity["state"] == state
        assert calls[0]["effect_id"] == gate.effect_id(effect)
    lease.release()
