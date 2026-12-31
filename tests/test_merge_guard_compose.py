"""The eight merge guards must all describe the same merge (#1436, ADR-052 A1)."""

from __future__ import annotations

import base64
import hashlib
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_merge_guard_guards import (
    _binding,
    _canonical,
    _checks,
    _isolation,
    _review,
    _scope,
    _submit,
    _trust,
)

from verdict.orchestration.merge_guard import evaluate

POLICY = {"merge_enable": True}


@pytest.fixture()
def evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Complete evidence for one merge, with a real checkout behind the origin guard."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    origin = "https://github.com/org/repo.git"
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=repo, check=True)
    parts = (_trust(), _binding(), _checks(), _review(), _scope(), _submit(), _isolation())
    merged: dict[str, Any] = {"repo_root": str(repo), "bound_repository": "org/repo"}
    for part in parts:
        merged.update(part)
    return merged


def test_complete_consistent_evidence_is_allowed(evidence: dict[str, Any]) -> None:
    decision = evaluate(evidence, POLICY)
    assert decision.refusals == ()
    assert decision.allowed


@pytest.mark.parametrize("policy", [None, {}, {"merge_enable": False}, {"merge_enable": "true"}])
def test_the_switch_refuses_even_complete_evidence(
    evidence: dict[str, Any], policy: dict[str, Any] | None
) -> None:
    assert evaluate(evidence, policy).refusals == ("merge_guard: switch off",)


def test_every_missing_field_refuses(evidence: dict[str, Any]) -> None:
    for field in evidence:
        partial = {k: v for k, v in evidence.items() if k != field}
        assert not evaluate(partial, POLICY).allowed, field


@pytest.mark.parametrize(
    "changed",
    [
        {"repository": "org/other", "ledger_repository": "org/other"},
        {"pr": 18, "ledger_pr": 18},
        {"run_id": "run-2", "ledger_run_id": "run-2"},
        {"revision": 10, "ledger_revision": 10},
        {"base_sha": "c" * 40, "bound_base_sha": "c" * 40, "expected_base_sha": "c" * 40},
    ],
)
def test_a_signature_for_another_merge_refuses(
    evidence: dict[str, Any], changed: dict[str, Any]
) -> None:
    # Each guard still passes on its own fields; only the comparison catches the mix.
    other = {**deepcopy(evidence), **changed}
    key = (other["repository"], other["pr"], other["head_sha"])
    other["submission_ledger"] = {key: {"state": "claimed", "submission_count": 0}}
    (refusal,) = evaluate(other, POLICY).refusals
    assert refusal.startswith("merge_guard: signed ")


def _sign(evidence: dict[str, Any], policy: dict[str, Any], **binding: Any) -> dict[str, Any]:
    """The same evidence with another binding or policy, validly signed by the operator."""
    signed = deepcopy(evidence)
    signed["binding"] |= binding
    signed["live_binding"] = dict(signed["binding"])
    signed["policy"] = policy
    signed["policy_sha256"] = hashlib.sha256(_canonical(policy)).hexdigest()
    signed["signed_payload"] = {
        "account_id": signed["account_id"],
        "nonce": signed["nonce"],
        "policy_sha256": signed["policy_sha256"],
        "binding": signed["binding"],
    }
    key = Ed25519PrivateKey.from_private_bytes(b"\x01" * 32)
    signed["signature"] = base64.b64encode(key.sign(_canonical(signed["signed_payload"]))).decode()
    return signed


@pytest.mark.parametrize(
    ("binding", "reason"),
    [
        ({"target_branch": "release"}, "target branch"),
        ({"head_sha": "c" * 40}, "signed head_sha"),
        ({"repo": "org/other"}, "signed repo"),
        ({"target_repository": "org/other"}, "signed target_repository"),
        ({"head_repository": "fork/repo"}, "signed head_repository"),
        ({"pr": 17.0}, "signed pr"),
        ({"head_branch": "feature"}, "head branch"),
        ({"head_branch": "verdict/issue-"}, "head branch"),
        ({"head_branch": "verdict/issue-1/../x"}, "head branch"),
        ({"head_branch": None}, "head branch"),
    ],
)
def test_a_validly_signed_but_wrong_binding_refuses(
    evidence: dict[str, Any], binding: dict[str, Any], reason: str
) -> None:
    assert evaluate(_sign(evidence, POLICY), POLICY).allowed
    (refusal,) = evaluate(_sign(evidence, POLICY, **binding), POLICY).refusals
    assert reason in refusal


@pytest.mark.parametrize(
    ("field", "signed_as", "value"),
    [
        *(("run_id", "run", value) for value in ("", " ", "unknown", 0, True, [])),
        *(("revision", "revision", value) for value in (True, -1, 1.5, "unknown", "")),
    ],
)
def test_an_unusable_run_or_revision_refuses_even_when_consistent(
    evidence: dict[str, Any], field: str, signed_as: str, value: Any
) -> None:
    signed = _sign(evidence, POLICY, **{signed_as: value})
    signed |= {field: value, f"ledger_{field}": value}
    (refusal,) = evaluate(signed, POLICY).refusals
    assert refusal.startswith(f"merge_guard: {field}")


@pytest.mark.parametrize("author", ["Reviewer-1", "reviewer-1 "])
def test_the_author_under_another_spelling_is_not_an_independent_reviewer(
    evidence: dict[str, Any], author: str
) -> None:
    (refusal,) = evaluate({**evidence, "author_identities": [author]}, POLICY).refusals
    assert "not independent" in refusal


def test_the_worker_under_another_spelling_is_not_a_separate_runtime(
    evidence: dict[str, Any],
) -> None:
    same = {"runtime_identity": "Runner", "candidate_identity": "runner "}
    (refusal,) = evaluate({**evidence, **same}, POLICY).refusals
    assert "shared with candidate" in refusal


@pytest.mark.parametrize(
    "field",
    [
        "ruleset_readable",
        "full_diff_covered",
        "impact_covered",
        "runtime_trusted",
        "ledger_available",
        "event_history_complete",
        "train_membership_known",
        "repository_binding_verified",
        "server_enforcement_verified",
    ],
)
@pytest.mark.parametrize("value", [1, "true", False])
def test_only_a_literal_true_is_a_yes(evidence: dict[str, Any], field: str, value: Any) -> None:
    assert not evaluate({**evidence, field: value}, POLICY).allowed


@pytest.mark.parametrize(
    "change",
    [
        {"author_families": []},
        {"risk_tier": "high", "approved_risk_tier": "high"},
        {"required_checks": [], "checks": []},
        {"signed_payload": {}},
    ],
)
def test_empty_or_high_risk_evidence_refuses(
    evidence: dict[str, Any], change: dict[str, Any]
) -> None:
    assert not evaluate({**evidence, **change}, POLICY).allowed


def test_each_author_needs_an_identifiable_family(evidence: dict[str, Any]) -> None:
    both = {**evidence, "author_identities": ["author-1", "author-2"]}
    assert not evaluate(both, POLICY).allowed
    both["author_families"] = {"author-1": "family-a", "other": "family-c"}
    assert not evaluate(both, POLICY).allowed
    both["author_families"] = {"author-1": "family-a", "author-2": "family-b"}
    assert not evaluate(both, POLICY).allowed  # reviewer belongs to family-b
    both["author_families"] = {"author-1": "family-a", "author-2": "family-a"}
    assert evaluate(both, POLICY).allowed


def test_a_repeated_check_refuses(evidence: dict[str, Any]) -> None:
    twice = {**evidence, "checks": evidence["checks"] * 2}
    (refusal,) = evaluate(twice, POLICY).refusals
    assert "duplicate" in refusal


def test_the_checkout_must_be_the_repository_under_evaluation(evidence: dict[str, Any]) -> None:
    # GitHub names ignore case, so the origin guard accepts this; the comparison does not.
    (refusal,) = evaluate({**evidence, "bound_repository": "ORG/repo"}, POLICY).refusals
    assert "bound repository" in refusal


def test_a_loosely_true_signed_switch_refuses(evidence: dict[str, Any]) -> None:
    (refusal,) = evaluate(_sign(evidence, {"merge_enable": 1}), POLICY).refusals
    assert "not the policy in force" in refusal


def test_a_signature_over_another_policy_refuses(evidence: dict[str, Any]) -> None:
    (refusal,) = evaluate(evidence, {**POLICY, "allow_high_risk": True}).refusals
    assert "not the policy in force" in refusal


def test_an_unknown_field_refuses(evidence: dict[str, Any]) -> None:
    decision = evaluate({**evidence, "looks_fine": True}, POLICY)
    assert decision.refusals == ("merge_guard: unknown evidence field: looks_fine",)
