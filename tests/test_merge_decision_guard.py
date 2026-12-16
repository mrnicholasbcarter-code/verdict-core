"""Tests for verdict/orchestration/merge_guard.py"""

from __future__ import annotations

import pytest

from verdict.orchestration import merge_guard
from verdict.orchestration.merge_guard import evaluate

# ---------------------------------------------------------------------------
# Helper: minimal valid evidence dict (only the fields _validate_evidence
# recognises: head_sha and base_sha)
# ---------------------------------------------------------------------------

_VALID_EVIDENCE: dict[str, str] = {
    "head_sha": "abc1234567890abcdef1234567890abcdef1234567890abcdef1234567890",
    "base_sha": "0000000000000000000000000000000000000000000000000000000000000000",
}


# ---------------------------------------------------------------------------
# Test 1: switch off refuses even when all evidence is valid
# ---------------------------------------------------------------------------


def test_refuses_with_switch_off_and_all_evidence_valid() -> None:
    policy = {"merge_enable": False}
    decision = evaluate(_VALID_EVIDENCE, policy)
    assert decision.allowed is False
    assert decision.refusals == ("merge_guard: switch off",)


# ---------------------------------------------------------------------------
# Test 2: an unbuilt guard refuses (all eight stubs refuse)
# ---------------------------------------------------------------------------


def test_unbuilt_guard_refuses() -> None:
    policy = {"merge_enable": True}
    decision = evaluate(_VALID_EVIDENCE, policy)
    assert decision.allowed is False
    # Every guard stub returns a refusal containing "not built yet";
    # assert on the specific text present in the tuple.
    assert len(decision.refusals) == 8
    assert all("not built yet" in r for r in decision.refusals)


# ---------------------------------------------------------------------------
# Test 3: unknown, missing or unreadable evidence field refuses
# ---------------------------------------------------------------------------


def test_unknown_or_unreadable_field_refuses() -> None:
    # --- unknown field ---
    evidence_with_extra = {
        "head_sha": "abc123...",
        "base_sha": "00000000...",
        "unknown_field": "value",
    }
    decision = evaluate(evidence_with_extra, {"merge_enable": True})
    assert decision.allowed is False
    assert "unknown evidence field" in decision.refusals[0]

    # --- missing required field ---
    evidence_missing = {"head_sha": "abc123..."}  # base_sha missing
    decision = evaluate(evidence_missing, {"merge_enable": True})
    assert decision.allowed is False
    assert "missing required evidence field" in decision.refusals[0]

    # --- unreadable (None) field ---
    evidence_none = {"head_sha": None, "base_sha": "00000000..."}
    decision = evaluate(evidence_none, {"merge_enable": True})
    assert decision.allowed is False
    assert "unreadable evidence field" in decision.refusals[0]

    # --- unreadable (empty string) field ---
    evidence_empty = {"head_sha": "", "base_sha": "00000000..."}
    decision = evaluate(evidence_empty, {"merge_enable": True})
    assert decision.allowed is False
    assert "unreadable evidence field" in decision.refusals[0]


def test_switch_defaults_off_without_policy() -> None:
    """With no policy at all the result is the switch-off refusal, never a guard result."""
    assert evaluate(_VALID_EVIDENCE).refusals == ("merge_guard: switch off",)
    assert evaluate(_VALID_EVIDENCE, {}).refusals == ("merge_guard: switch off",)


def test_only_literal_true_enables_the_switch() -> None:
    """A truthy non-bool (string, 1) must not turn the switch on."""
    for value in ("true", "yes", 1, [1]):
        decision = evaluate(_VALID_EVIDENCE, {"merge_enable": value})
        assert decision.refusals == ("merge_guard: switch off",), value


@pytest.mark.parametrize("slot", range(8))
def test_a_raising_guard_refuses_and_never_escapes(
    monkeypatch: pytest.MonkeyPatch, slot: int
) -> None:
    def boom(_evidence: object) -> str | None:
        raise RuntimeError("guard exploded")

    guards = list(merge_guard.GUARDS)
    guards[slot] = boom
    monkeypatch.setattr(merge_guard, "GUARDS", tuple(guards))
    decision = evaluate(_VALID_EVIDENCE, {"merge_enable": True})
    assert decision.allowed is False
    assert any("raised RuntimeError" in r for r in decision.refusals)
    assert len(decision.refusals) == 8
