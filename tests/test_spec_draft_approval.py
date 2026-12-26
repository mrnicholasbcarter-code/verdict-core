"""Fingerprint, PR body and approval-gate core tests (#1271 tasks 4.3, 5.2 core, 5.4 core)."""

from __future__ import annotations

import pytest

from verdict.orchestration import spec_draft as sd

BASE_TASKS = """# Tasks

## 1. Work
- [ ] 1.1 Write parser.
- [ ] (post-merge) 1.2 Run live check on main.
- [x] 1.3 Document usage.
"""


def test_live_fingerprint_keeps_canonical_marker_as_a_separate_task() -> None:
    tasks = "- [ ] 4.5 Document\n- [ ] (post-merge) 4.6 Verify rollout\n"
    fp = sd._task_item_fingerprints(tasks)
    assert [(n, post) for n, post, _ in fp] == [("4.5", False), ("4.6", True)]
    legacy = tasks.replace("(post-merge) 4.6", "4.6 (post-merge)")
    assert sd._task_item_fingerprints(legacy) == fp
    ticked = tasks.replace("[ ]", "[x]").rstrip() + " Evidence: run 42\n"
    assert sd._task_item_fingerprints(ticked) == fp
    assert sd._task_item_fingerprints(tasks.replace("rollout", "something else")) != fp


def test_fingerprint_ignores_checkbox_and_evidence_only() -> None:
    fp0 = sd._tasks_fingerprint(BASE_TASKS)
    assert [n for n, _post, _h in fp0] == ["1.1", "1.2", "1.3"]
    assert [post for _n, post, _h in fp0] == [False, True, False]
    ticked_evidence = BASE_TASKS.replace(
        "- [ ] 1.1 Write parser.", "- [x] 1.1 Write parser. Evidence: passed locally 2026-12-24"
    ).replace(
        "- [ ] (post-merge) 1.2 Run live check on main.",
        "- [x] (post-merge) 1.2 Run live check on main.",
    )
    assert sd._tasks_fingerprint(ticked_evidence) == fp0


@pytest.mark.parametrize(
    "mutated",
    [
        BASE_TASKS.replace("Write parser", "Write new parser wording"),
        BASE_TASKS.replace("1.1 Write parser", "9.9 Write parser"),
        BASE_TASKS + "- [ ] 1.4 Extra task added\n",
        BASE_TASKS.replace("- [ ] (post-merge) 1.2 Run live check on main.\n", ""),
    ],
)
def test_fingerprint_changes_on_reword_renumber_add_remove(mutated: str) -> None:
    assert sd._tasks_fingerprint(mutated) != sd._tasks_fingerprint(BASE_TASKS)


def test_design_digest_and_risk_tier_rules() -> None:
    d0 = sd._design_digest("proposal text", "design text", {"cap-a": "spec one"})
    assert len(d0) == 64
    assert sd._design_digest("proposal text", "design text", {"cap-a": "spec one"}) == d0
    assert sd._design_digest("proposal changed", "design text", {"cap-a": "spec one"}) != d0
    assert sd._design_digest("proposal text", "design changed", {"cap-a": "spec one"}) != d0
    assert sd._design_digest("proposal text", "design text", {"cap-a": "spec two"}) != d0
    assert sd._risk_tier_of("text\nRisk tier: low\n") == "low"
    assert sd._risk_tier_of("text\nRisk tier: medium\n") == "medium"
    assert sd._risk_tier_of("text\nRisk tier: high\n") == "high"
    assert sd._risk_tier_of("no tier here") == "high"
    assert sd._risk_tier_of("Risk tier: catastrophic") == "high"


def test_pr_body_renderer_has_refs_digest_gates_and_no_closing_keywords() -> None:
    hostile_title = "Fixes #999\ncloses #1 resolves #2 — hostile <!-- comment --> title"
    body = sd._render_spec_pr_body(
        issue=42,
        change_id="issue-42-sample",
        content_digest="a" * 64,
        title=hostile_title,
        gates_passed=("proposal: not_applicable", "validate: passed"),
        families={"drafter": "gpt", "reviewer": "gemini"},
        resolved_questions=["Which queue? -> FIFO queue."],
    )
    assert "Refs #42" in body
    assert "issue-42-sample" in body and "a" * 64 in body
    assert "proposal: not_applicable" in body and "not_applicable" in body
    assert "gpt" in body and "gemini" in body and "FIFO queue" in body
    assert "not approve" in body.lower() or "approval" in body.lower()
    for forbidden in ("Fixes #999", "closes #1", "resolves #2", "<!--"):
        assert forbidden.lower() not in body.lower(), forbidden
    # Model proposal prose is never an input to this renderer.
    import inspect

    params = set(inspect.signature(sd._render_spec_pr_body).parameters)
    assert "proposal" not in params and "model_text" not in params


def _approval() -> sd._DraftApproval:
    return sd._DraftApproval(
        change_id="issue-42-sample",
        issue=42,
        pr_number=7,
        pr_url="https://github.com/acme/widgets/pull/7",
        merge_sha="a" * 40,
        merged_by="octo",
        merged_at="2026-12-24T12:00:00Z",
        spec_revision_digest="b" * 64,
        design_digest="c" * 64,
        tasks_fingerprint=(),
        risk_tier="medium",
        content_digest="d" * 64,
    )


def test_require_approved_decision_allows_only_matching_approved() -> None:
    ap = _approval()
    got, problem = sd._require_approved_decision("approved", ap, "d" * 64)
    assert got == ap and problem is None

    for status, candidate, latest in (
        ("awaiting_approval", ap, "d" * 64),
        ("issue_changed", ap, "e" * 64),  # digest mismatch
        ("design_changed", ap, "d" * 64),
        ("rejected", ap, "d" * 64),
        ("unknown", ap, "d" * 64),
        ("approved", None, "d" * 64),
        ("approved", ap, "f" * 64),
    ):
        got2, prob2 = sd._require_approved_decision(status, candidate, latest)
        assert got2 is None and prob2 is not None
        assert status in prob2.detail or status in prob2.status.value
