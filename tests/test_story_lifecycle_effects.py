from __future__ import annotations

import fcntl
from pathlib import Path

import pytest

from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryFencedOutError, StoryLease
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
        "deliver_publish": "local-proven-by-death",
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


def test_interrupted_publish_is_adopted_after_fenced_lease_takeover(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-publish-recovery")
    first = StoryLease.acquire(ledger, ttl_seconds=30)
    effect = Effect(
        "DELIVER", "deliver_publish", "story-42", 0, {"run_id": "story-42", "issue": 42}, "none"
    )
    first_gate = EffectGate(first, "owner/repo", 42)
    published: list[str] = []
    publication_identities: list[dict[str, object]] = []
    original_append = first.append
    dispatched = False

    def append(kind: str, fields: dict[str, object]) -> None:
        if dispatched and kind == "outcome":
            raise RuntimeError("simulated death before outcome fsync")
        original_append(kind, fields)

    first.append = append  # type: ignore[method-assign]

    def publish(identity: dict[str, object]) -> str:
        nonlocal dispatched
        publication_identities.append(identity)
        published.append("https://github.example/pr/42")
        dispatched = True
        return published[0]

    with pytest.raises(RuntimeError, match="before outcome fsync"):
        first_gate.run(effect, publish, lambda _identity: None)

    old_fence = first.fence
    fcntl.flock(first._lock_file.fileno(), fcntl.LOCK_UN)
    resumed = StoryLease.acquire(ledger, ttl_seconds=30, run_dir=ledger.directory)
    try:
        assert resumed.fence > old_fence
        assert ledger.fold()[-1].fields["action"] == "takeover"
        dispatched = False
        with pytest.raises(StoryFencedOutError):
            first.append("outcome", {"status": "late"})

        resumed_gate = EffectGate(resumed, "owner/repo", 42)
        observations: list[dict[str, object]] = []

        def read_record(identity: dict[str, object]) -> dict[str, object]:
            observations.append(identity)
            return {"identity": publication_identities[0], "pr_url": published[0]}

        duplicate_dispatches: list[dict[str, object]] = []
        adopted = resumed_gate.run(
            effect,
            lambda identity: duplicate_dispatches.append(identity) or "duplicate publication",
            read_record,
        )
        replay = resumed_gate.run(
            effect,
            lambda identity: duplicate_dispatches.append(identity) or "duplicate publication",
            read_record,
        )

        expected = {"identity": publication_identities[0], "pr_url": published[0]}
        assert observations == [publication_identities[0]]
        assert adopted == expected
        assert replay == expected
        assert duplicate_dispatches == []
        assert published == ["https://github.example/pr/42"]
        outcomes = [
            entry
            for entry in ledger.fold()
            if entry.kind == "outcome"
            and entry.fields.get("effect_id") == resumed_gate.effect_id(effect)
        ]
        assert [entry.fields["status"] for entry in outcomes] == ["adopted"]
    finally:
        resumed.release()
        first._lock_file.close()


def test_adopted_effect_replay_returns_recorded_publication(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-adopted-replay")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 42)
    effect = Effect("DELIVER", "deliver_publish", "story-42", 0, {"run_id": "story-42"}, "none")
    identity = gate.intent(effect)
    persisted = {"identity": identity, "pr_url": "https://github.example/pr/42"}
    calls: list[dict[str, object]] = []

    def read(_identity: dict[str, object]) -> dict[str, object]:
        return persisted

    first = gate.run(effect, lambda value: calls.append(value), read)
    replay = gate.run(effect, lambda value: calls.append(value), read)

    assert first == persisted
    assert replay == persisted
    assert calls == []
    lease.release()
