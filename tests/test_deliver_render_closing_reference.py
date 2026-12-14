"""The closing reference in a delivered PR body is ``Refs #N``, never auto-closing.

Decision (#1557, #1565): Verdict references the issue with ``Refs`` and never a GitHub
auto-closing keyword. The story driver (#1560) closes the issue only after installed-main
closeout and live proof, not at merge, so the delivered PR must only reference the issue.
This test fails if the rendered reference becomes ``Closes #N`` or any other auto-closing
form, and passes with ``Refs #N``.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from verdict.orchestration.deliver import (
    DeliverPlan,
    NodeSummary,
    ReviewEvidence,
    VerificationResult,
)
from verdict.orchestration.deliver_render import ISSUE_REFERENCE_KEYWORD, render_pull_request

# Any GitHub auto-closing keyword attached to the issue, by ``#N`` or an issue URL.
_AUTO_CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b"
    r"[\s:]*"
    r"(?:#\d+|https?://\S*?/issues/\d+)",
    re.IGNORECASE,
)


def _plan(**overrides: object) -> DeliverPlan:
    plan = DeliverPlan(
        run_id="run-1",
        goal="add feature x",
        issue_number=42,
        base_branch="main",
        head_branch="verdict/issue-42-feature",
        integration_commit="b" * 40,
        receipt_path=Path("/runs/run-1/receipt.json"),
        receipt_digest="sha256:" + "c" * 64,
        events_digest="sha256:" + "d" * 64,
        openspec_change="verdict-deliver",
        nodes=(
            NodeSummary(
                node_id="n1",
                kind="implement",
                final_state="VALIDATED",
                commit="a" * 40,
                routes=("openai/gpt-x",),
                verification=(VerificationResult(command="pytest -q", exit_code=0),),
            ),
        ),
        review=ReviewEvidence(
            status="PASS",
            reviewer="ocr",
            route_id="anthropic/claude-y",
            blocking=0,
            level="family",
            implementer_families=("openai",),
            reviewer_family="anthropic",
        ),
    )
    return replace(plan, **overrides) if overrides else plan


@pytest.mark.parametrize("issue_number", [1, 42, 1565])
def test_body_references_issue_with_refs(issue_number: int) -> None:
    body = render_pull_request(_plan(issue_number=issue_number)).body
    assert f"Refs #{issue_number}" in body


@pytest.mark.parametrize("issue_number", [1, 42, 1565])
def test_body_has_no_auto_closing_keyword(issue_number: int) -> None:
    body = render_pull_request(_plan(issue_number=issue_number)).body
    match = _AUTO_CLOSING.search(body)
    assert match is None, f"auto-closing keyword in delivered body: {match!r}"


def test_keyword_constant_is_refs() -> None:
    # The single source of the closing reference keyword. If this is changed to an
    # auto-closing form, the assertion below and the rendered-body test both fail.
    assert ISSUE_REFERENCE_KEYWORD == "Refs"


def test_auto_closing_regex_catches_closes_form() -> None:
    # Guard: the detector would catch the forbidden form if the renderer ever emitted it,
    # so test_body_has_no_auto_closing_keyword is a real check, not a vacuous one.
    assert _AUTO_CLOSING.search("Closes #42")
    assert _AUTO_CLOSING.search("resolved: #7")
    assert _AUTO_CLOSING.search("Fixes https://github.com/o/r/issues/9")
    assert _AUTO_CLOSING.search("Refs #42") is None
