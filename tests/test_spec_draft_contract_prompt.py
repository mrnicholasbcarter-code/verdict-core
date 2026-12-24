"""Full output contract documented in drafter prompt and self-describing details (#1271)."""

import json

from verdict.orchestration import spec_draft as sd


def test_prompt_documents_all_shape_contract_rules() -> None:
    t = sd._INSTRUCTIONS
    for token in (
        "## Why",
        "## What Changes",
        "## Capabilities",
        "## Impact",
        "## Context",
        "## Goals / Non-Goals",
        "## Decisions",
        "## Risks / Trade-offs",
        "Security / trust implications",
        "Routing / context / memory implications",
        "Migration / rollback",
        "ADR impact",
        "# Tasks",
        "## 1.",
        "Risk tier:",
        "verbatim",
        "(post-merge)",
        "[a-z][a-z0-9-]{1,40}",
        "# Spec Delta",
        "### Requirement:",
        "3",
        "12",
        "30",
        "HTML comments",
        "closing keyword",
        "URLs",
    ):
        assert token in t, token


def test_parse_details_self_describe_and_rejection_detail_specific() -> None:
    _, p1 = sd._parse_draft_output(json.dumps({"proposal": "a"}))
    assert p1 is not None and "proposal" in p1.detail
    bad_cap = {
        "proposal": "a",
        "design": "b",
        "tasks": "c",
        "specs": [{"capability": "Bad_Name", "content": "x"}],
    }
    _, p2 = sd._parse_draft_output(json.dumps(bad_cap))
    assert p2 is not None and "[a-z][a-z0-9-]{1,40}" in p2.detail
    hidden = {
        "proposal": "<!-- hi -->",
        "design": "b",
        "tasks": "c",
        "specs": [{"capability": "foo-bar", "content": "# Spec Delta\n### Requirement: X"}],
    }
    _, p3 = sd._parse_draft_output(json.dumps(hidden))
    assert (
        p3 is not None
        and p3.status is sd._DraftStatus.SHAPE_INVALID
        and p3.detail != "shape_invalid"
    )
