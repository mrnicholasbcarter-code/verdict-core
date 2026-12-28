"""A revision sees every gate finding; the stored outcome stays short."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from verdict.orchestration import spec_draft as sd

FINDINGS = [
    f"Pre-merge task 3.{n} is not a concrete verification plan: it lacks an explicit owner, "
    "source of evidence, timing, pass criteria, and fail-closed stop condition."
    for n in range(1, 13)
]


def _revision_prompt(problem: sd._DraftOutcome | None) -> str:
    prompts: list[str] = []
    bundle = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={})

    def draft(prompt: str, _budget: Any) -> tuple[sd._DraftBundle, None]:
        prompts.append(prompt)
        return bundle, None

    outcomes = iter([problem, None])
    result, final = sd._run_revision_loop(
        "INITIAL", draft=draft, gates=[lambda _bundle, _budget: next(outcomes)]
    )
    assert result is bundle and final is None
    return prompts[1]


def test_every_builder_finding_reaches_the_next_draft() -> None:
    outcome = sd._evaluate_builder_payload(json.dumps({"blocking": FINDINGS}))
    assert outcome is not None and len(outcome.detail) <= sd._DETAIL_LIMIT
    prompt = _revision_prompt(outcome)
    assert all(finding in prompt for finding in FINDINGS)


def test_every_review_finding_and_the_detail_reach_the_next_draft() -> None:
    review = SimpleNamespace(
        status="FAIL", findings=FINDINGS, findings_lost=0, detail="Rework section 3."
    )
    outcome = sd._evaluate_review_result(review)
    assert outcome is not None and len(outcome.detail) <= sd._DETAIL_LIMIT
    prompt = _revision_prompt(outcome)
    assert all(finding in prompt for finding in FINDINGS)
    assert "Rework section 3." in prompt


def test_feedback_is_bounded_and_says_what_it_left_out() -> None:
    outcome = sd._evaluate_builder_payload(json.dumps({"blocking": ["x" * 1500] * 20}))
    assert outcome is not None
    assert len(outcome.feedback) <= sd._FEEDBACK_LIMIT
    assert outcome.feedback.endswith("more finding(s) not shown")


def test_feedback_is_redacted_before_it_is_bounded() -> None:
    secret = "ghp_" + "a1B2" * 9
    outcome = sd._evaluate_builder_payload(json.dumps({"blocking": [f"leaks {secret} here"]}))
    assert outcome is not None
    assert secret not in outcome.feedback and secret not in outcome.detail


def test_outcomes_without_findings_feed_back_their_detail() -> None:
    prompt = _revision_prompt(sd._DraftOutcome(sd._DraftStatus.SHAPE_INVALID, "missing heading"))
    assert "shape_invalid: missing heading" in prompt


def test_the_drafter_is_told_what_a_verification_task_must_name() -> None:
    assert (
        "Every verification task names its owner, source of evidence, timing, pass criteria "
        "and fail-closed stop." in sd._INSTRUCTIONS
    )


def test_one_oversized_finding_is_cut_and_hides_no_other() -> None:
    outcome = sd._evaluate_builder_payload(json.dumps({"blocking": ["a" * 13_000, "short one"]}))
    assert outcome is not None
    first, second = outcome.feedback.splitlines()
    assert first.startswith("- aaaa") and first.endswith(" [cut]")
    assert len(first) <= sd._FINDING_LIMIT + len("- ")
    assert second == "- short one"


def test_a_later_finding_that_fits_is_kept() -> None:
    findings = ["x" * 1900] * 7 + ["short one"]
    outcome = sd._evaluate_builder_payload(json.dumps({"blocking": findings}))
    assert outcome is not None and len(outcome.feedback) <= sd._FEEDBACK_LIMIT
    assert outcome.feedback.splitlines()[-2:] == ["- short one", "- 1 more finding(s) not shown"]
