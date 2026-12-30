"""Builder check, independent review and revision loop tests (#1271 tasks 3.2-3.4)."""

from __future__ import annotations

import json
from typing import Any

from tests.test_spec_draft_gates import _valid_texts
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import ReviewResult


def _bundle() -> sd._DraftBundle:
    b, p = sd._parse_draft_output(json.dumps(_valid_texts()))
    assert b is not None and p is None
    return b


def test_builder_accepts_one_json_fence_without_discarding_findings() -> None:
    clean = '```json\n{"blocking": []}\n```'
    assert sd._evaluate_builder_payload(clean) is None
    blocked = sd._evaluate_builder_payload('```json\n{"blocking": ["Which queue?"]}\n```')
    assert blocked is not None and blocked.status is sd._DraftStatus.BUILDER_BLOCKED
    for raw in (
        clean + " extra",
        "preface " + clean,
        clean + "\n" + clean,
        clean[:-3],
        clean.replace("[]", "[1]"),
        clean.replace("json", "python"),
    ):
        result = sd._evaluate_builder_payload(raw)
        assert result is not None and result.status is sd._DraftStatus.SHAPE_INVALID


def test_builder_output_strict_schema_and_questions() -> None:
    out_ok = sd._evaluate_builder_payload('{"blocking": []}')
    assert out_ok is None
    out_blocked = sd._evaluate_builder_payload('{"blocking": ["Which queue?"]}')
    assert out_blocked is not None and out_blocked.status is sd._DraftStatus.BUILDER_BLOCKED
    for bad in ('{"blocking": [1]}', '{"blocking": "x"}', '{"questions": []}', "{bad"):
        out = sd._evaluate_builder_payload(bad)
        assert out is not None and out.status is sd._DraftStatus.SHAPE_INVALID, bad


def test_reviewer_family_exclusion_and_none_available() -> None:
    # Drafter family gpt excluded: pick claude route even if gpt appears first.
    chosen, problem = sd._select_reviewer_route(
        ["cx/gpt-6-luna", "cc/claude-sonnet-4"], exclude_families=frozenset({"gpt"})
    )
    assert chosen == "cc/claude-sonnet-4" and problem is None

    # Selector returns only same-family or empty -> no_independent_reviewer, never review_failed.
    for candidates in (["cx/gpt-5.5"], [], [""]):
        none, prob = sd._select_reviewer_route(candidates, exclude_families=frozenset({"gpt"}))
        assert (
            none is None
            and prob is not None
            and prob.status is sd._DraftStatus.NO_INDEPENDENT_REVIEWER
        )


def test_review_result_pass_and_fail_mapping() -> None:
    ok = ReviewResult(status="PASS", reviewer="ocr", route_id="cc/claude", findings=[])
    assert sd._evaluate_review_result(ok) is None
    conflict = ReviewResult(status="PASS", reviewer="ocr", route_id="cc/claude", findings=["bug"])
    blocked = sd._evaluate_review_result(conflict)
    assert blocked is not None and blocked.status is sd._DraftStatus.REVIEW_FAILED
    assert "PASS with 1 finding" in blocked.detail
    for r in (
        ReviewResult(status="ERROR", reviewer="ocr", route_id="cc/claude", findings=[]),
        ReviewResult(
            status="CHANGES_REQUESTED", reviewer="ocr", route_id="cc/claude", findings=["bug"]
        ),
    ):
        out = sd._evaluate_review_result(r)
        assert out is not None and out.status is sd._DraftStatus.REVIEW_FAILED


def test_verbose_finding_does_not_hide_next_defect_from_revision() -> None:
    prompts: list[str] = []
    review = ReviewResult(
        status="PASS",
        reviewer="ocr",
        route_id="cc/claude",
        findings=["Duplicate approvals. " + "x" * 510, "Reject stale SHA"],
    )

    def draft(prompt: str, budget: Any) -> tuple[sd._DraftBundle, None]:
        prompts.append(prompt)
        return _bundle(), None

    bundle, failure = sd._run_revision_loop(
        "BASE", draft=draft, gates=[lambda *_: sd._evaluate_review_result(review)], max_revisions=1
    )
    assert bundle is None and failure is not None
    assert failure.status is sd._DraftStatus.REVIEW_FAILED
    assert len(failure.detail) <= 500
    assert "PASS with 2 finding" in failure.detail
    assert prompts[1].index("Duplicate approvals") < prompts[1].index("Reject stale SHA")


def test_many_verbose_defects_keep_their_identifiers_and_redact_before_clipping() -> None:
    findings = [f"D{i:02}: " + "x" * 70 for i in range(15)]
    findings[0] = "D00: " + "y" * 16 + " ghp_" + "a" * 24
    failure = sd._evaluate_review_result(
        ReviewResult(status="FAIL", reviewer="ocr", route_id="cc/claude", findings=findings)
    )
    assert failure is not None and len(failure.detail) <= 500
    assert "ghp_" not in failure.detail
    assert "D00:" in failure.detail and "D14:" in failure.detail


def test_short_findings_that_fit_are_not_dropped() -> None:
    findings = [f"Defect {i}" for i in range(21)]
    failure = sd._evaluate_review_result(
        ReviewResult(status="FAIL", reviewer="ocr", route_id="cc/claude", findings=findings)
    )
    assert failure is not None and "Defect 20" in failure.detail


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, s: float) -> None:
        self.now += s


def test_gate_order_and_cross_gate_two_revision_cap() -> None:
    b = _bundle()
    events: list[str] = []
    prompts: list[str] = []

    def draft(prompt: str, budget: Any) -> tuple[sd._DraftBundle | None, sd._DraftOutcome | None]:
        prompts.append(prompt)
        events.append("draft")
        return b, None

    def shape_gate(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        events.append("shape")
        # Round 1 shape fails, rounds 2 and 3 pass.
        if events.count("shape") == 1:
            return sd._DraftOutcome("shape_invalid", "bad shape detail")
        return None

    def validate_gate(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        events.append("validate")
        if events.count("validate") == 1:
            return sd._DraftOutcome("validate_failed", "validator output text")
        return None

    def builder_gate(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        events.append("builder")
        return sd._DraftOutcome("builder_blocked", "blocking question")

    _b_ok, out = sd._run_revision_loop(
        "BASE PROMPT",
        draft=draft,
        gates=[shape_gate, validate_gate, builder_gate],
        clock=FakeClock(),
    )
    # Rounds: 1 shape fails -> rev1; 2 shape passes validate fails -> rev2; 3 builder fails with revisions exhausted.
    assert out.status is sd._DraftStatus.BUILDER_BLOCKED
    assert events == [
        "draft",
        "shape",
        "draft",
        "shape",
        "validate",
        "draft",
        "shape",
        "validate",
        "builder",
    ]
    assert len(prompts) == 3  # initial + at most 2 revisions; third revision never requested
    assert "bad shape detail" in prompts[1] and "BASE PROMPT" in prompts[1]
    # Both failures must remain ordered inside one untrusted-data fence.
    assert prompts[2].count("<<<GATE-FEEDBACK-") == 1
    assert (
        prompts[2].index("<<<GATE-FEEDBACK-")
        < prompts[2].index("bad shape detail")
        < prompts[2].index("validator output text")
        < prompts[2].index("\nGATE-FEEDBACK-")
    )


def test_non_retryable_outcomes_stop_immediately_without_revision() -> None:
    b = _bundle()
    prompts: list[str] = []

    def draft(prompt: str, budget: Any) -> tuple[Any, Any]:
        prompts.append(prompt)
        return b, None

    def route_gate(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        return sd._DraftOutcome("no_independent_reviewer", "none admitted")

    later_calls: list[str] = []

    def later(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        later_calls.append("x")
        return None

    _b1, out = sd._run_revision_loop("P", draft=draft, gates=[route_gate, later], clock=FakeClock())
    assert out.status is sd._DraftStatus.NO_INDEPENDENT_REVIEWER
    assert len(prompts) == 1 and later_calls == []


def test_call_ceiling_eight_stops_with_budget_exhausted() -> None:
    b = _bundle()
    clock = FakeClock()
    draft_calls: list[str] = []

    def draft(prompt: str, budget: Any) -> tuple[Any, Any]:
        draft_calls.append(prompt)
        # Loop charges one call for draft itself; gate also uses model calls.
        return b, None

    def greedy_gate(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        budget.charge_call()
        budget.charge_call()
        budget.charge_call()
        return sd._DraftOutcome("review_failed", "keep fixing")

    _b2, out = sd._run_revision_loop("P", draft=draft, gates=[greedy_gate], clock=clock)
    assert out.status is sd._DraftStatus.BUDGET_EXHAUSTED
    assert len(draft_calls) <= 3


def test_wall_clock_deadline_stops_before_dispatch() -> None:
    b = _bundle()
    clock = FakeClock()

    def draft(prompt: str, budget: Any) -> tuple[Any, Any]:
        clock.advance(2500.0)  # crosses 2400s wall ceiling inside first draft
        return b, None

    calls: list[str] = []

    def g1(bundle: Any, budget: Any) -> sd._DraftOutcome | None:
        calls.append("g1")
        return None

    _b3, out = sd._run_revision_loop("P", draft=draft, gates=[g1], clock=clock, wall_seconds=2400.0)
    assert out.status is sd._DraftStatus.BUDGET_EXHAUSTED and calls == []


def test_feedback_nonce_redraws_on_collision() -> None:
    nonces = iter(["deadbeef", "cafebabe1234"])
    block = sd._fence_feedback(
        "failure mentions deadbeef inside", nonce_factory=lambda: next(nonces)
    )
    assert "<<<GATE-FEEDBACK-cafebabe1234" in block and "<<<GATE-FEEDBACK-deadbeef" not in block
