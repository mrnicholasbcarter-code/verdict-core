"""Focused tests for SPECIFY evidence timing prompt contract and gate feedback."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.test_spec_draft_gates import _valid_texts
from tests.test_spec_draft_repo_context import _FakeExecutor, _make_live_deps
from tests.test_spec_draft_repo_context import _ratings as _repo_ratings
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import ReviewResult

_ratings = _repo_ratings

_SYNTHETIC_ACCEPTANCE = (
    "Installed CLI `demo-tool status --check` exits 0 after merge and external "
    "checkpoint store reports state=settled with receipt_id matching the run."
)


def _synthetic_input() -> sd._DraftInput:
    return sd._DraftInput(
        title="Verify rollout status reporting",
        size="size:M",
        goal="Report rollout state deterministically without claiming unavailable live proof.",
        outcome="Operators verify installed CLI output and external checkpoint state post-merge.",
        acceptance_check=_SYNTHETIC_ACCEPTANCE,
    )


def _assert_timing_contract(prompt: str) -> None:
    low = prompt.lower()
    for term in (
        "present facts",
        "future verification",
        "never invent",
        "pending acceptance tasks",
        "owner",
        "source",
        "timing",
        "pass criteria",
        "fail-closed stop",
        "pre-merge",
        "merged main",
        "(post-merge)",
        "design-blocking",
        "never defer",
        "acceptance requirement",
    ):
        assert term in low, f"missing {term!r} in prompt"


def test_drafter_prompt_separates_present_facts_from_pending_checks() -> None:
    nonces = iter(["1728" + "f" * 28, "1723" + "e" * 28])
    prompt = sd._build_fenced_prompt(
        _synthetic_input(),
        repo_context="base_sha: 1234567890abcdef\n- verdict/story_lifecycle/stage.py\n",
        nonce_factory=lambda: next(nonces),
    )
    assert "You have no tools." in prompt
    assert "<<<ISSUE-DATA-" in prompt
    assert "<<<REPO-CONTEXT-" in prompt
    assert _SYNTHETIC_ACCEPTANCE in prompt
    _assert_timing_contract(prompt)


def test_live_builder_and_reviewer_prompts_carry_timing_and_blocking_rules(
    tmp_path: Path, _ratings: None
) -> None:
    executor = _FakeExecutor(
        [
            SimpleNamespace(ok=True, output='{"blocking": []}'),
            SimpleNamespace(ok=True, output='{"status":"PASS","findings":[],"detail":"ok"}'),
        ]
    )
    deps = _make_live_deps(tmp_path, executor)
    bundle = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={})

    deps["set_repo_context"]("base_sha: 1234567890abcdef\n- verdict/story_lifecycle/stage.py\n")
    assert deps["builder_call"](bundle) == '{"blocking": []}'
    review = deps["reviewer_call"]("pc/gemini-gamma:free", bundle)
    assert review.status == "PASS" and review.findings == []

    for call in executor.calls:
        prompt = call["prompt"]
        low = prompt.lower()
        assert call["tools"] is False
        assert "You have no tools." in prompt
        assert "<<<REPO-CONTEXT-" in prompt
        _assert_timing_contract(prompt)
        for term in (
            "not run yet",
            "unsupported positive claims",
            "deferred design decisions",
            "marked (post-merge)",
            "dropped acceptance requirements",
            "unverifiable live proof",
            "vague or untestable",
        ):
            assert term in low, f"missing {term!r} in gate prompt"


def test_gate_blockers_survive_and_feedback_keeps_prompt_and_acceptance() -> None:
    data = _synthetic_input()
    bundle, problem = sd._parse_draft_output(json.dumps(_valid_texts()))
    assert bundle is not None and problem is None

    blocker = sd._evaluate_builder_payload(
        json.dumps(
            {
                "blocking": [
                    "Missing design-blocking prerequisite: checkpoint schema owner is undecided.",
                    "Build prerequisite wrongly marked (post-merge).",
                ]
            }
        )
    )
    assert blocker is not None and blocker.status is sd._DraftStatus.BUILDER_BLOCKED
    assert "design-blocking prerequisite" in blocker.detail

    review_fail = sd._evaluate_review_result(
        ReviewResult(
            status="FAIL",
            reviewer="ocr",
            route_id="pc/gemini",
            findings=["Unverifiable live proof claimed as present fact."],
        )
    )
    assert review_fail is not None and review_fail.status is sd._DraftStatus.REVIEW_FAILED

    review_pass_with_findings = sd._evaluate_review_result(
        ReviewResult(
            status="PASS",
            reviewer="ocr",
            route_id="pc/gemini",
            findings=["Deferred design decision into (post-merge) task."],
        )
    )
    assert (
        review_pass_with_findings is not None
        and review_pass_with_findings.status is sd._DraftStatus.REVIEW_FAILED
    )

    prompts_seen: list[str] = []

    def _draft(prompt: str, _budget: Any) -> tuple[sd._DraftBundle | None, sd._DraftOutcome | None]:
        prompts_seen.append(prompt)
        return bundle, None

    def _gate(_b: sd._DraftBundle, _budget: Any) -> sd._DraftOutcome | None:
        return blocker if len(prompts_seen) == 1 else None

    final_bundle, err = sd._run_revision_loop(
        sd._build_fenced_prompt(data, repo_context="base_sha: 1234567890abcdef\n"),
        draft=_draft,
        gates=[_gate],
    )
    assert err is None and final_bundle is not None and len(prompts_seen) == 2
    assert _SYNTHETIC_ACCEPTANCE in prompts_seen[1]
    assert "<<<GATE-FEEDBACK-" in prompts_seen[1]
    assert "builder_blocked:" in prompts_seen[1]
    assert "design-blocking prerequisite" in prompts_seen[1]
    _assert_timing_contract(prompts_seen[1])
