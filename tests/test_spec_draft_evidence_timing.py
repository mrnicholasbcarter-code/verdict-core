"""TDD tests for SPECIFY evidence timing boundary across drafter and gates."""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_spec_draft_gates import _valid_texts
from tests.test_spec_draft_repo_context import _FakeExecutor, _FakeSelector, _verdict
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import ReviewResult

_SYNTHETIC_ISSUE = 9001
_SYNTHETIC_ACCEPTANCE = (
    "Installed CLI `demo-tool status --check` exits 0 after merge and external "
    "checkpoint store reports state=settled with receipt_id matching the run."
)


@pytest.fixture
def _ratings(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_planner_band import _record, _score, _snapshot

    routes = ["pa/claude-alpha", "pb/gpt-beta", "pc/gemini-gamma"]
    snap = _snapshot(*[_record(r, (r,), aa_intelligence=_score(85)) for r in routes])
    monkeypatch.setattr("verdict.metadata.store.load_store", lambda: snap)


def _synthetic_input() -> sd._DraftInput:
    return sd._DraftInput(
        title="Verify rollout status reporting",
        size="size:M",
        goal="Report rollout state deterministically without claiming unavailable live proof.",
        outcome="Operators verify installed CLI output and external checkpoint state post-merge.",
        acceptance_check=_SYNTHETIC_ACCEPTANCE,
    )


def _make_deps(tmp_path: Path, executor: _FakeExecutor) -> dict[str, Any]:
    frontier = [_verdict("pa/claude-alpha:free")]
    worker = [_verdict("pb/gpt-beta:free"), _verdict("pc/gemini-gamma:free")]
    selector = _FakeSelector(frontier, worker)
    return sd._build_live_specify_draft_deps(
        root=tmp_path,
        home=tmp_path / "home",
        issue=_SYNTHETIC_ISSUE,
        gateway="http://gateway.invalid",
        selector_factory=lambda *a, **kw: selector,
        executor=executor,
    )


def _assert_common_evidence_timing_terms(prompt: str) -> None:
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
        "design-blocking",
        "never defer",
        "acceptance requirement",
    ):
        assert term in low, f"missing {term!r} in prompt"
    # Generic policy: no pilot issue numbers or special-cased references.
    for forbidden in ("1728", "1723", "1722", "l44", "pilot"):
        assert forbidden not in low, f"unexpected pilot reference {forbidden!r}"


def test_drafter_prompt_separates_present_facts_from_future_verification() -> None:
    data = _synthetic_input()
    prompt = sd._build_fenced_prompt(
        data, repo_context="base_sha: 1234567890abcdef\n- verdict/story_lifecycle/stage.py\n"
    )
    assert "You have no tools." in prompt
    assert "<<<ISSUE-DATA-" in prompt
    assert "<<<REPO-CONTEXT-" in prompt
    assert _SYNTHETIC_ACCEPTANCE in prompt
    _assert_common_evidence_timing_terms(prompt)
    assert "never" in sd._EVIDENCE_TIMING_POLICY.lower()
    assert sd._EVIDENCE_TIMING_POLICY in sd._INSTRUCTIONS


def test_live_builder_and_reviewer_prompts_enforce_evidence_timing_without_weakening(
    tmp_path: Path, _ratings: None
) -> None:
    executor = _FakeExecutor(
        [
            SimpleNamespace(ok=True, output='{"blocking": []}'),
            SimpleNamespace(ok=True, output='{"status":"PASS","findings":[],"detail":"ok"}'),
        ]
    )
    deps = _make_deps(tmp_path, executor)
    bundle = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={})

    assert len(inspect.signature(deps["builder_call"]).parameters) == 1
    assert len(inspect.signature(deps["reviewer_call"]).parameters) == 2

    deps["set_repo_context"]("base_sha: 1234567890abcdef\n- verdict/story_lifecycle/stage.py\n")
    assert deps["builder_call"](bundle) == '{"blocking": []}'
    review = deps["reviewer_call"]("pc/gemini-gamma:free", bundle)
    assert review.status == "PASS" and review.findings == []

    builder_prompt = executor.calls[0]["prompt"]
    reviewer_prompt = executor.calls[1]["prompt"]

    for prompt, call in ((builder_prompt, executor.calls[0]), (reviewer_prompt, executor.calls[1])):
        assert call["tools"] is False
        assert "You have no tools." in prompt
        assert "<<<REPO-CONTEXT-" in prompt
        assert sd._EVIDENCE_TIMING_POLICY in prompt
        _assert_common_evidence_timing_terms(prompt)
        low = prompt.lower()
        assert "unsupported positive claims" in low
        assert "deferred design decisions" in low
        assert "vague" in low and "untestable" in low
        assert "dropped acceptance requirements" in low
        assert "claimed" in low and "proof" in low
        assert "not run yet" in low or "has not run yet" in low

    assert '{"blocking": ["..."]}' in builder_prompt
    assert '{"status":"PASS","findings":[],"detail":"why it passes"}' in reviewer_prompt
    assert "unverifiable live proof" in reviewer_prompt.lower()


def test_gates_preserve_negative_verdicts_and_feedback_loop_keeps_acceptance() -> None:
    data = _synthetic_input()
    texts = _valid_texts()
    planned_tasks = (
        "# Tasks\n\n"
        "## 1. Rollout verification\n"
        "- [ ] 1.1 Implement status reporter and test with pytest verify.\n"
        "- [ ] (post-merge) 1.2 Verify installed CLI `demo-tool status --check` and external "
        "checkpoint state=settled (owner: release operator; source: installed CLI and checkpoint "
        "store; timing: post-merge before closing; pass criteria: exit 0 and matching receipt_id; "
        "fail-closed stop: halt rollout and mark blocked on mismatch or unavailability).\n"
    )
    texts["tasks"] = planned_tasks
    bundle, problem = sd._parse_draft_output(json.dumps(texts))
    assert bundle is not None and problem is None

    # Concrete planned future verification passes when builder & reviewer pass.
    assert sd._evaluate_builder_payload('{"blocking": []}') is None
    assert (
        sd._evaluate_review_result(
            ReviewResult(status="PASS", reviewer="ocr", route_id="pc/gemini", findings=[])
        )
        is None
    )

    # Mandatory blockers remain strictly blocking (no bypass).
    mandatory_block = sd._evaluate_builder_payload(
        json.dumps(
            {
                "blocking": [
                    "Missing design-blocking prerequisite: checkpoint schema owner is undecided.",
                    "Unsupported positive claim: claims installed CLI already exited 0.",
                    "Vague check: task 1.2 lacks fail-closed stop criteria.",
                ]
            }
        )
    )
    assert mandatory_block is not None
    assert mandatory_block.status is sd._DraftStatus.BUILDER_BLOCKED
    assert "design-blocking prerequisite" in mandatory_block.detail
    assert "Unsupported positive claim" in mandatory_block.detail

    # Builder malformed JSON still fails closed.
    malformed = sd._evaluate_builder_payload("not json")
    assert malformed is not None and malformed.status is sd._DraftStatus.SHAPE_INVALID

    # Reviewer FAIL and PASS-with-findings and findings_lost remain strictly blocking.
    rev_fail = sd._evaluate_review_result(
        ReviewResult(
            status="FAIL",
            reviewer="ocr",
            route_id="pc/gemini",
            findings=["Unverifiable live proof claimed as KNOWN; dropped acceptance requirement."],
            detail="fix evidence timing",
        )
    )
    assert rev_fail is not None and rev_fail.status is sd._DraftStatus.REVIEW_FAILED
    assert "Unverifiable live proof" in rev_fail.detail

    rev_pass_with_findings = sd._evaluate_review_result(
        ReviewResult(
            status="PASS",
            reviewer="ocr",
            route_id="pc/gemini",
            findings=["Deferred design decision into post-merge task."],
            detail="mostly fine",
        )
    )
    assert (
        rev_pass_with_findings is not None
        and rev_pass_with_findings.status is sd._DraftStatus.REVIEW_FAILED
    )
    assert "PASS with 1 finding(s)" in rev_pass_with_findings.detail

    rev_lost = sd._evaluate_review_result(
        SimpleNamespace(status="PASS", findings=[], findings_lost=1, detail="truncated")
    )
    assert rev_lost is not None and rev_lost.status is sd._DraftStatus.REVIEW_FAILED

    # Revision loop keeps initial policy + unchanged acceptance_check and feeds back blockers.
    prompts_seen: list[str] = []
    attempt = 0

    def _draft(prompt: str, _budget: Any) -> tuple[sd._DraftBundle | None, sd._DraftOutcome | None]:
        nonlocal attempt
        attempt += 1
        prompts_seen.append(prompt)
        # Simulate model omitting acceptance_check on revision; stamper must preserve verbatim.
        raw = (
            replace(bundle, proposal=bundle.proposal.replace(_SYNTHETIC_ACCEPTANCE, ""))
            if attempt > 1
            else bundle
        )
        return sd._with_verbatim_acceptance(raw, data.acceptance_check), None

    def _builder_gate(_b: sd._DraftBundle, _budget: Any) -> sd._DraftOutcome | None:
        if attempt == 1:
            return mandatory_block
        return None

    final_bundle, loop_err = sd._run_revision_loop(
        sd._build_fenced_prompt(data, repo_context="base_sha: 1234567890abcdef\n"),
        draft=_draft,
        gates=[_builder_gate],
    )
    assert loop_err is None and final_bundle is not None
    assert len(prompts_seen) == 2
    assert _SYNTHETIC_ACCEPTANCE in final_bundle.proposal
    assert _SYNTHETIC_ACCEPTANCE in prompts_seen[1]
    assert sd._EVIDENCE_TIMING_POLICY in prompts_seen[1]
    assert "<<<GATE-FEEDBACK-" in prompts_seen[1]
    assert "design-blocking prerequisite" in prompts_seen[1]
    assert "builder_blocked:" in prompts_seen[1]


def test_revision_omitting_acceptance_still_retains_verbatim_check() -> None:
    texts = _valid_texts()
    texts["proposal"] = texts["proposal"].replace("## Acceptance check", "## Notes")
    bundle, problem = sd._parse_draft_output(json.dumps(texts))
    assert bundle is not None and problem is None
    assert _SYNTHETIC_ACCEPTANCE not in bundle.proposal

    stamped = sd._with_verbatim_acceptance(bundle, _SYNTHETIC_ACCEPTANCE)
    assert _SYNTHETIC_ACCEPTANCE in stamped.proposal
