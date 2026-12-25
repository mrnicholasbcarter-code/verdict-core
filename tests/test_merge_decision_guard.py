"""Tests for verdict/orchestration/merge_guard.py"""

from __future__ import annotations

import pytest

from verdict.orchestration import merge_guard
from verdict.orchestration.merge_guard import evaluate

# ---------------------------------------------------------------------------
# Minimal valid SHA evidence for exercising the registry, without guard-specific evidence.
# ---------------------------------------------------------------------------

_VALID_EVIDENCE: dict[str, str] = {"head_sha": "a" * 40, "base_sha": "b" * 40}


# ---------------------------------------------------------------------------
# Test 1: switch off refuses even when all evidence is valid
# ---------------------------------------------------------------------------


def test_refuses_with_switch_off_and_all_evidence_valid() -> None:
    policy = {"merge_enable": False}
    decision = evaluate(_VALID_EVIDENCE, policy)
    assert decision.allowed is False
    assert decision.refusals == ("merge_guard: switch off",)


# ---------------------------------------------------------------------------
# Test 2: every built guard refuses when its evidence is absent
# ---------------------------------------------------------------------------


def test_built_guards_refuse_when_guard_evidence_is_missing() -> None:
    decision = evaluate(_VALID_EVIDENCE, {"merge_enable": True})
    expected_guards = (
        "merge_origin",
        "merge_trust",
        "merge_binding",
        "merge_checks",
        "merge_review",
        "merge_scope",
        "merge_submit",
        "merge_isolation",
    )
    assert decision.allowed is False
    assert len(decision.refusals) == len(expected_guards)
    assert tuple(refusal.split(":", 1)[0] for refusal in decision.refusals) == expected_guards
    assert all("not built yet" not in refusal for refusal in decision.refusals)
    assert all("missing" in refusal or "repository" in refusal for refusal in decision.refusals)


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
