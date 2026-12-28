"""Exact-head merge readiness. This module never submits a merge.

A pull request is merge-ready only when the live head, evidenced head, review
and every check name the same 40-hex SHA, the review passed, and every check is
green. Missing or empty critical fields fail closed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_GREEN = frozenset({"success", "skipped", "neutral"})


@dataclass(frozen=True)
class MergeReadiness:
    ready: bool
    reason: str
    head_sha: str = ""


def evaluate_merge_readiness(evidence: Mapping[str, Any] | None) -> MergeReadiness:
    """Return whether ``evidence`` is merge-ready on one exact head. Never merges."""
    if not isinstance(evidence, Mapping) or not evidence:
        return MergeReadiness(False, "evidence missing")
    head = _sha(evidence.get("head_sha"))
    evidenced = _sha(evidence.get("evidenced_head_sha"))
    if head is None:
        return MergeReadiness(False, "head_sha missing or malformed")
    if evidenced is None:
        return MergeReadiness(False, "evidenced_head_sha missing or malformed", head)
    if head != evidenced:
        return MergeReadiness(False, "head moved", head)
    base = evidence.get("base_sha")
    evidenced_base = evidence.get("evidenced_base_sha")
    base_branch = evidence.get("base_branch")
    if base is None and evidenced_base is None:
        if not isinstance(base_branch, str) or not base_branch.strip():
            return MergeReadiness(False, "base missing", head)
    else:
        live_base = _sha(base)
        bound_base = _sha(evidenced_base)
        if live_base is None or bound_base is None:
            return MergeReadiness(False, "base_sha missing or malformed", head)
        if live_base != bound_base:
            return MergeReadiness(False, "base moved", head)
    checks = evidence.get("checks")
    if not isinstance(checks, Sequence) or isinstance(checks, (str, bytes)) or not checks:
        return MergeReadiness(False, "checks missing", head)
    for item in checks:
        if not isinstance(item, Mapping):
            return MergeReadiness(False, "check evidence malformed", head)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return MergeReadiness(False, "check name missing", head)
        check_head = _sha(item.get("head_sha"))
        if check_head is None:
            return MergeReadiness(False, f"check {name} head missing", head)
        if check_head != head:
            return MergeReadiness(False, f"check {name} is not on exact head", head)
        status = str(item.get("status") or "").lower()
        if status != "completed":
            return MergeReadiness(False, f"check {name} is not complete", head)
        conclusion = item.get("conclusion")
        if not isinstance(conclusion, str) or conclusion.lower() not in _GREEN:
            return MergeReadiness(False, f"check {name} is not green", head)
    review = evidence.get("review")
    if not isinstance(review, Mapping) or not review:
        return MergeReadiness(False, "review missing", head)
    review_head = _sha(review.get("head_sha"))
    if review_head is None:
        return MergeReadiness(False, "review head missing", head)
    if review_head != head:
        return MergeReadiness(False, "review is not for exact head", head)
    review_status = review.get("status")
    if not isinstance(review_status, str) or not review_status.strip():
        return MergeReadiness(False, "review status missing", head)
    if review_status != "PASS":
        return MergeReadiness(False, "review did not PASS", head)
    return MergeReadiness(True, "exact-head review and checks green", head)


def _sha(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if len(text) != 40 or any(character not in "0123456789abcdef" for character in text):
        return None
    return text
