"""Holder-death recovery transitions and remaining named crash cases."""

from __future__ import annotations

import fcntl
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import spec_draft as sd
from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.binding import MergeAuthority, MergeDeniedError, ReadRunBindingPort
from verdict.story_lifecycle.controller import Ports, advance
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import (
    LedgerCorruptError,
    SchemaVersionUnsupportedError,
    StageEntry,
    StageLedger,
)
from verdict.story_lifecycle.machine import StoryState
from verdict.story_lifecycle.recovery import recover_takeover, resume_state

DIGEST = "b" * 64


class FakeIntake:
    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        authorize()
        return {"status": "accepted"}


def test_takeover_enters_recovering_then_restores_prior_state(tmp_path: Path) -> None:
    home = tmp_path / "home"
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    story_id = "story-42-" + "b" * 12
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", story_id)
    ports = Ports(
        FakeIntake(),
        home,
        lambda _story: None,
        resolver=lambda root: identity,
        runner=lambda argv, **kwargs: __import__("subprocess").CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    first = advance(tmp_path / "repo", 42, ports=ports)
    assert first.state is StoryState.RESEARCH
    abandoned = StoryLease.acquire(ledger, ttl_seconds=30)
    fcntl.flock(abandoned._lock_file.fileno(), fcntl.LOCK_UN)
    abandoned._lock_file.close()
    resumed = advance(tmp_path / "repo", 42, ports=ports)
    assert resumed.state is StoryState.SPECIFY
    events = [entry.fields.get("event") for entry in ledger.fold() if entry.kind == "transition"]
    assert "recovery_started" in events
    assert "recovery_completed" in events
    assert resume_state(ledger.fold()) is StoryState.SPECIFY


def test_recover_takeover_helper_records_typed_transitions(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    ledger.append(
        "transition", {"from": "INTAKE", "to": "EXECUTE", "event": "run_started"}, fence=1
    )
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        restored = recover_takeover(StoryState.EXECUTE, ledger=ledger, lease=lease)
    assert restored is StoryState.EXECUTE
    kinds = [entry.fields.get("to") for entry in ledger.fold() if entry.kind == "transition"]
    assert kinds[-2:] == ["RECOVERING", "EXECUTE"]


@pytest.mark.parametrize(
    "mismatch",
    [
        {"head": "c" * 40},
        {"repository": "Other/Project"},
        {"effect_id": "foreign"},
        {"issue": True},
    ],
)
def test_takeover_blocks_mismatched_identity(tmp_path: Path, mismatch: dict[str, Any]) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        gate = EffectGate(lease, "Acme/Project", 1)
        expected = gate.intent(Effect("SPECIFY", "design_pr", "spec/1", 0, {"head": "a" * 40}))
        observed = {"identity": {**expected, **mismatch}, "state": "OPEN"}
        state = recover_takeover(
            StoryState.SPECIFY, ledger=ledger, lease=lease, reconcile=lambda _: observed
        )
        assert not any(entry.kind == "outcome" for entry in ledger.fold())
        assert state is StoryState.BLOCKED
        assert ledger.fold()[-1].fields["reason"] == "effect_unconfirmed"


@pytest.mark.parametrize(
    "candidates",
    [
        [{"state": "OPEN"}],
        [{"identity": {"effect_id": "foreign"}}],
        [{"identity": {"effect_id": "e1"}, "truncated": True}],
        [{"identity": {"effect_id": "e1"}, "unreadable": True}],
        [{"identity": {"effect_id": "e1"}}] * 2,
    ],
)
def test_takeover_cannot_rely_on_envelope_identity(
    tmp_path: Path, candidates: list[dict[str, Any]]
) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        expected = {"effect_id": "e1"}
        lease.append("intent", {"effect_id": "e1", "identity": expected})
        observed = {"identity": expected, "candidates": candidates}
        state = recover_takeover(
            StoryState.SPECIFY, ledger=ledger, lease=lease, reconcile=lambda _: observed
        )
        assert state is StoryState.BLOCKED
        assert not any(entry.kind == "outcome" for entry in ledger.fold())


@pytest.mark.parametrize("identity", [None, {}, {"effect_id": "other"}])
def test_takeover_requires_identity_bound_to_pending_effect(tmp_path: Path, identity: Any) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        lease.append("intent", {"effect_id": "e1", "identity": identity})
        state = recover_takeover(
            StoryState.SPECIFY,
            ledger=ledger,
            lease=lease,
            reconcile=lambda _: {"identity": identity},
        )
        assert state is StoryState.BLOCKED
        assert not any(entry.kind == "outcome" for entry in ledger.fold())


def test_takeover_unconfirmed_create_stays_pending(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        gate = EffectGate(lease, "Acme/Project", 42)
        gate.intent(Effect("SPECIFY", "design_pr", "spec/42", 0, {}))
        state = recover_takeover(
            StoryState.SPECIFY, ledger=ledger, lease=lease, reconcile=lambda _: None
        )
        assert state is StoryState.BLOCKED
        assert not any(entry.kind == "outcome" for entry in ledger.fold())


def test_takeover_reader_cannot_change_expected_head(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-recover")

    def read(intent: StageEntry) -> dict[str, Any]:
        intent.fields["identity"]["head"] = "c" * 40
        return {"identity": intent.fields["identity"], "state": "OPEN"}

    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        gate = EffectGate(lease, "Acme/Project", 42)
        gate.intent(Effect("SPECIFY", "design_pr", "spec/42", 0, {"head": "a" * 40}))
        state = recover_takeover(StoryState.SPECIFY, ledger=ledger, lease=lease, reconcile=read)
        assert state is StoryState.BLOCKED
        assert not any(entry.kind == "outcome" for entry in ledger.fold())


def test_takeover_rejects_previous_head_for_same_effect(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        gate = EffectGate(lease, "Acme/Project", 42)
        old = gate.intent(Effect("READY", "ready_mark", "pr/7", 0, {"head": "a" * 40}, "state-set"))
        gate.intent(Effect("READY", "ready_mark", "pr/7", 0, {"head": "c" * 40}, "state-set"))
        state = recover_takeover(
            StoryState.READY, ledger=ledger, lease=lease, reconcile=lambda _: {"identity": old}
        )
        assert state is StoryState.BLOCKED
        assert not any(entry.kind == "outcome" for entry in ledger.fold())


def test_takeover_adopts_closed_match_once_and_replays_candidate(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-recover")
    effect = Effect("SPECIFY", "design_pr", "spec/42", 0, {"head": "a" * 40})
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        gate = EffectGate(lease, "Acme/Project", 42)
        gate.intent(effect)
        gate.not_dispatched(effect, previous_writer_dead=True, revoke_verified=True)
        expected = gate.intent(effect)
        match = {"identity": {**expected, "pr_number": 7}, "state": "CLOSED"}
        restored = recover_takeover(
            StoryState.SPECIFY,
            ledger=ledger,
            lease=lease,
            reconcile=lambda _: {"candidates": [match]},
        )
        assert restored is StoryState.SPECIFY
        replay = gate.run(effect, lambda _: pytest.fail("duplicate create"), lambda _: None)
        assert replay == match
        outcomes = [entry.fields for entry in ledger.fold() if entry.kind == "outcome"]
        assert [o["status"] for o in outcomes] == ["not_dispatched", "adopted"]
        assert outcomes[-1]["effect_id"] == expected["effect_id"]


def test_manual_unbound_denied_at_merge_port(tmp_path: Path) -> None:
    port = MergeAuthority(ReadRunBindingPort("Acme/Project", tmp_path))
    try:
        port.authorize("story-42-" + "b" * 12, {"binding": "manual_unbound"})
    except MergeDeniedError as exc:
        assert "run_binding_missing" in str(exc) or "merge_authority_disabled" in str(exc)
    else:
        raise AssertionError("merge port must deny")


def test_tampered_ledger_names_first_bad_seq(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-tamper")
    ledger.append("transition", {"to": "INTAKE"}, fence=1)
    ledger.append("transition", {"to": "RESEARCH"}, fence=1)
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("RESEARCH", "SPECIFY")
    ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        ledger.fold()
    except LedgerCorruptError as exc:
        assert exc.seq == 2
    else:
        raise AssertionError("tamper must fail closed")


def test_unsupported_schema_writes_nothing(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-schema")
    ledger.append("transition", {"to": "INTAKE"}, fence=1)
    raw = ledger.path.read_text(encoding="utf-8").replace(
        '"schema_version":"1.0"', '"schema_version":"2.0"'
    )
    ledger.path.write_text(raw, encoding="utf-8")
    before = ledger.path.read_bytes()
    try:
        ledger.append("transition", {"to": "PLAN"}, fence=2)
    except (SchemaVersionUnsupportedError, LedgerCorruptError):
        pass
    else:
        raise AssertionError("unsupported schema must refuse writes")
    assert ledger.path.read_bytes() == before


def test_spec_draft_reconcile_does_not_fabricate_identity_or_state() -> None:
    expected = {
        "repository": "Acme/Project",
        "issue": 42,
        "target": "spec/42",
        "branch": "spec/42",
        "base": "main",
        "effect_id": "e" * 64,
    }
    # Missing observed identity must never be filled in from the requested identity.
    assert (
        sd._reconcile_design_pr(expected, lambda _req: {"state": "OPEN", "pr_url": "https://x/1"})
        is None
    )
    # Missing state must never default to OPEN.
    assert sd._reconcile_design_pr(expected, lambda _req: {"identity": dict(expected)}) is None
    # Empty state fails closed.
    assert (
        sd._reconcile_design_pr(expected, lambda _req: {"identity": dict(expected), "state": ""})
        is None
    )
    # Non-callable finder fails closed.
    assert sd._reconcile_design_pr(expected, None) is None


def test_spec_draft_reconcile_validates_singleton_candidate_identity() -> None:
    expected = {
        "repository": "Acme/Project",
        "issue": 42,
        "target": "spec/42",
        "branch": "spec/42",
        "base": "main",
        "effect_id": "e" * 64,
    }
    # Foreign identity must be rejected.
    foreign = {"identity": {**expected, "branch": "spec/99"}, "state": "OPEN"}
    assert sd._reconcile_design_pr(expected, lambda _req: foreign) is None
    # Singleton candidates envelope with foreign identity must be rejected.
    envelope_foreign = {"identity": dict(expected), "candidates": [foreign]}
    assert sd._reconcile_design_pr(expected, lambda _req: envelope_foreign) is None
    # The envelope's identity is independently authoritative and may not be
    # discarded when a singleton candidate is selected.
    contradictory_envelope = {
        "identity": {**expected, "branch": "spec/99"},
        "candidates": [{"identity": dict(expected), "state": "OPEN"}],
    }
    assert sd._reconcile_design_pr(expected, lambda _req: contradictory_envelope) is None
    # Zero or multiple candidates fail closed.
    assert sd._reconcile_design_pr(expected, lambda _req: {"candidates": []}) is None
    assert (
        sd._reconcile_design_pr(expected, lambda _req: {"candidates": [foreign, foreign]}) is None
    )
    assert sd._reconcile_design_pr(expected, lambda _req: []) is None
    assert (
        sd._reconcile_design_pr(
            expected,
            lambda _req: [
                {"identity": dict(expected), "state": "OPEN"},
                {"identity": dict(expected), "state": "OPEN"},
            ],
        )
        is None
    )

    # Exact match preserves observed identity (including extra observed keys) and enum state.
    observed_identity = {**expected, "pr_number": 7}
    match = {
        "identity": observed_identity,
        "state": sd._DraftStatus.AWAITING_APPROVAL,
        "pr_url": "https://x/7",
    }
    adopted = sd._reconcile_design_pr(expected, lambda _req: {"candidates": [match]})
    assert adopted is not None
    assert adopted["identity"]["pr_number"] == 7
    assert adopted["state"] is sd._DraftStatus.AWAITING_APPROVAL


def test_spec_draft_reconcile_rejects_malformed_and_truncated() -> None:
    expected = {
        "repository": "Acme/Project",
        "issue": 42,
        "target": "spec/42",
        "effect_id": "e" * 64,
    }
    for payload in (
        None,
        "OPEN",
        42,
        {"identity": dict(expected), "state": "OPEN", "truncated": True},
        {"identity": dict(expected), "state": "OPEN", "truncated": "yes"},
        {"identity": dict(expected), "state": "OPEN", "unreadable": True},
        {"identity": dict(expected), "state": "OPEN", "unreadable": 1},
        {"identity": "bad", "state": "OPEN"},
        {"identity": dict(expected), "state": 123},
        {"identity": dict(expected), "state": True},
    ):

        def find_payload(_request: dict[str, Any], value: Any = payload) -> Any:
            return value

        assert sd._reconcile_design_pr(expected, find_payload) is None


def test_spec_draft_dispatch_payload_preserves_enum_status() -> None:
    outcome = sd._DraftOutcome(
        sd._DraftStatus.AWAITING_APPROVAL, "ready", pr_url="https://x/pr/42", charge_budget=False
    )
    payload = sd._draft_dispatch_payload(outcome)
    assert payload["status"] is sd._DraftStatus.AWAITING_APPROVAL
    assert payload["pr_url"] == "https://x/pr/42"
    assert payload["charge_budget"] is False


def test_spec_draft_outcome_fails_closed_on_malformed_status() -> None:
    with pytest.raises(ValueError):
        sd._DraftOutcome("not-a-valid-status")
    with pytest.raises(ValueError):
        sd._DraftOutcome(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        sd._DraftOutcome(42)  # type: ignore[arg-type]
