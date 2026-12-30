"""The eight merge guards must all describe the same merge (#1436, ADR-052 A1)."""

from __future__ import annotations

import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from test_merge_guard_guards import _binding, _checks, _isolation, _review, _scope, _submit, _trust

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


def test_a_signature_over_another_policy_refuses(evidence: dict[str, Any]) -> None:
    (refusal,) = evaluate(evidence, {**POLICY, "allow_high_risk": True}).refusals
    assert "not the policy in force" in refusal


def test_an_unknown_field_refuses(evidence: dict[str, Any]) -> None:
    decision = evaluate({**evidence, "looks_fine": True}, POLICY)
    assert decision.refusals == ("merge_guard: unknown evidence field: looks_fine",)
