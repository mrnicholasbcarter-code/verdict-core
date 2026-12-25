from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from verdict.orchestration import merge_guard

HEAD = "a" * 40


def _review() -> dict[str, Any]:
    """Return complete review evidence accepted by the pure review guard."""
    return {
        "head_sha": HEAD,
        "reviewed_head_sha": HEAD,
        "status": "PASS",
        "author_identities": ["author-1"],
        "reviewer_identity": "reviewer-1",
        "author_families": ["family-a"],
        "reviewer_family": "family-b",
        "full_diff_covered": True,
        "impact_covered": True,
    }


def test_refuses_unknown_authorship() -> None:
    evidence = _review()
    evidence["author_identities"] = []
    assert "authorship unknown" in (merge_guard._merge_review_guard(evidence) or "")


def test_refuses_same_family_reviewer() -> None:
    evidence = _review()
    evidence["reviewer_family"] = evidence["author_families"][0]
    assert "reviewer family is not independent" in (merge_guard._merge_review_guard(evidence) or "")


def test_refuses_incomplete_diff_or_impact_coverage() -> None:
    for field in ("full_diff_covered", "impact_covered"):
        evidence = _review()
        evidence[field] = False
        refusal = merge_guard._merge_review_guard(evidence)
        assert refusal is not None
        assert "coverage incomplete" in refusal


def test_accepts_independent_review_for_exact_head() -> None:
    evidence = _review()
    assert evidence["status"] == "PASS"
    assert evidence["head_sha"] == evidence["reviewed_head_sha"]
    assert evidence["reviewer_identity"] not in evidence["author_identities"]
    assert evidence["reviewer_family"] not in evidence["author_families"]
    assert merge_guard._merge_review_guard(evidence) is None


def test_refuses_stale_or_replayed_review_after_head_changes() -> None:
    evidence = _review()
    evidence["head_sha"] = "c" * 40
    assert "not for exact head" in (merge_guard._merge_review_guard(evidence) or "")


def test_refuses_reviewer_identity_that_matches_author() -> None:
    evidence = deepcopy(_review())
    evidence["reviewer_identity"] = evidence["author_identities"][0]
    assert "reviewer is not independent of author" in (
        merge_guard._merge_review_guard(evidence) or ""
    )


@pytest.mark.parametrize(
    "field",
    (
        "head_sha",
        "reviewed_head_sha",
        "status",
        "author_identities",
        "reviewer_identity",
        "author_families",
        "reviewer_family",
        "full_diff_covered",
        "impact_covered",
    ),
)
def test_refuses_missing_review_evidence(field: str) -> None:
    evidence = _review()
    del evidence[field]
    assert merge_guard._merge_review_guard(evidence) is not None
