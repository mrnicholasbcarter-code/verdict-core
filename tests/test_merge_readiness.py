"""Exact-head merge readiness fails closed and never merges."""

from __future__ import annotations

from typing import Any

import pytest

from verdict.orchestration.merge_readiness import evaluate_merge_readiness

HEAD = "a" * 40
OTHER = "b" * 40
BASE = "c" * 40


def _ready(**overrides: object) -> dict[str, object]:
    evidence: dict[str, object] = {
        "head_sha": HEAD,
        "evidenced_head_sha": HEAD,
        "base_sha": BASE,
        "evidenced_base_sha": BASE,
        "checks": [
            {"name": "ci-ok", "status": "completed", "conclusion": "success", "head_sha": HEAD}
        ],
        "review": {"head_sha": HEAD, "status": "PASS"},
    }
    evidence.update(overrides)
    return evidence


def test_complete_exact_head_evidence_is_ready() -> None:
    result = evaluate_merge_readiness(_ready())
    assert result.ready is True
    assert result.head_sha == HEAD


def test_missing_evidence_fails_closed() -> None:
    assert evaluate_merge_readiness(None).ready is False
    assert evaluate_merge_readiness({}).reason == "evidence missing"


def test_moved_or_malformed_head_fails_closed() -> None:
    assert evaluate_merge_readiness(_ready(head_sha=OTHER)).reason == "head moved"
    assert evaluate_merge_readiness(_ready(head_sha="abc")).ready is False
    assert evaluate_merge_readiness(_ready(evidenced_head_sha="")).ready is False


def test_check_on_other_head_or_not_green_fails_closed() -> None:
    stale = _ready(
        checks=[{"name": "lint", "status": "completed", "conclusion": "success", "head_sha": OTHER}]
    )
    assert "exact head" in evaluate_merge_readiness(stale).reason
    red = _ready(
        checks=[{"name": "lint", "status": "completed", "conclusion": "failure", "head_sha": HEAD}]
    )
    assert evaluate_merge_readiness(red).ready is False
    assert evaluate_merge_readiness(_ready(checks=[])).reason == "checks missing"


def test_review_must_pass_on_exact_head() -> None:
    moved = _ready(review={"head_sha": OTHER, "status": "PASS"})
    assert evaluate_merge_readiness(moved).reason == "review is not for exact head"
    failed = _ready(review={"head_sha": HEAD, "status": "FAIL"})
    assert evaluate_merge_readiness(failed).reason == "review did not PASS"
    assert evaluate_merge_readiness(_ready(review={})).reason == "review missing"


def test_base_advance_fails_closed() -> None:
    assert evaluate_merge_readiness(_ready(base_sha=OTHER)).reason == "base moved"
    missing_base = _ready()
    del missing_base["base_sha"]
    del missing_base["evidenced_base_sha"]
    assert evaluate_merge_readiness(missing_base).reason == "base missing"
    branch_only = _ready(base_branch="main")
    del branch_only["base_sha"]
    del branch_only["evidenced_base_sha"]
    assert evaluate_merge_readiness(branch_only).ready is True


def test_empty_check_name_fails_closed() -> None:
    evidence = _ready(
        checks=[{"name": "", "status": "completed", "conclusion": "success", "head_sha": HEAD}]
    )
    assert evaluate_merge_readiness(evidence).reason == "check name missing"


def test_missing_or_empty_check_status_fails_closed() -> None:
    missing = _ready(checks=[{"name": "ci-ok", "conclusion": "success", "head_sha": HEAD}])
    empty = _ready(
        checks=[{"name": "ci-ok", "status": "", "conclusion": "success", "head_sha": HEAD}]
    )
    assert evaluate_merge_readiness(missing).reason == "check ci-ok is not complete"
    assert evaluate_merge_readiness(empty).reason == "check ci-ok is not complete"


class _CoerciveConclusion:
    """A non-string conclusion whose ``str()`` would read as a green token."""

    def __str__(self) -> str:
        return "success"


def _one_check(conclusion: Any) -> dict[str, object]:
    return _ready(
        checks=[
            {"name": "ci-ok", "status": "completed", "conclusion": conclusion, "head_sha": HEAD}
        ]
    )


def test_cleared_conclusion_is_not_green() -> None:
    result = evaluate_merge_readiness(_one_check("cleared"))
    assert result.ready is False
    assert result.reason == "check ci-ok is not green"


@pytest.mark.parametrize(
    "conclusion",
    [
        "cleared",
        "CLEARED",
        "Cleared",
        "passed",
        "success-ish",
        "",
        None,
        True,
        1,
        ["success"],
        _CoerciveConclusion(),
    ],
)
def test_unknown_conclusion_is_never_green(conclusion: Any) -> None:
    result = evaluate_merge_readiness(_one_check(conclusion))
    assert result.ready is False
    assert result.reason == "check ci-ok is not green"


@pytest.mark.parametrize("conclusion", ["success", "skipped", "neutral", "SUCCESS"])
def test_known_green_conclusions_stay_ready(conclusion: str) -> None:
    assert evaluate_merge_readiness(_one_check(conclusion)).ready is True
