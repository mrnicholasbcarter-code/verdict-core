"""Prompt validator-template rules match vendored and OpenSpec strict validators (#1271)."""

from pathlib import Path

from verdict.openspec_vendor.validate_openspec_change import validate_change
from verdict.orchestration import spec_draft as sd


def test_prompt_has_all_validator_template_tokens() -> None:
    t = sd._INSTRUCTIONS
    for tok in (
        "## ADDED Requirements",
        "## Acceptance Criteria",
        "### New Capabilities",
        "- [ ] (post-merge) 1.2",
        "KNOWN:",
        "INFERRED:",
        "NOT AVAILABLE:",
    ):
        assert tok in t, tok


def test_documented_template_passes_vendored_validator(tmp_path: Path) -> None:
    cd = tmp_path / "change"
    (cd / "specs" / "foo-cap").mkdir(parents=True)
    proposal = (
        "# Proposal: X\n\n## Why\nW\n\n## What Changes\nC\n\n## Capabilities\n\n### New Capabilities\n- `foo-cap`: cap.\n\n"
        "## Impact\nKNOWN: code exists. INFERRED: none. NOT AVAILABLE: proof.\n\n"
        "Risk tier: low\n\nAcceptance: check\n\n## Acceptance Criteria\n- Passes.\n\n## Acceptance check\n\nThe check passes.\n"
    )
    design = (
        "# Design: X\n\n## Context\nC\n\n## Goals / Non-Goals\nG\n\n## Decisions\n1. D\n\n## Risks / Trade-offs\nR\n\n"
        "## Security / trust implications\nFail closed.\n\n## Routing / context / memory implications\nRoute.\n\n"
        "## Migration / rollback\nStop.\n\n## ADR impact\nNone.\n"
    )
    tasks = "# Tasks\n\n## 1. Work\n- [ ] 1.1 Implement unit and test with pytest verify.\n- [ ] (post-merge) 1.2 Run check.\n"
    spec = "# Spec Delta: Foo\n\n## ADDED Requirements\n\n### Requirement: Works\nIt works.\n\n#### Scenario: ok\n- **WHEN** run\n- **THEN** pass\n"
    (cd / "proposal.md").write_text(proposal)
    (cd / "design.md").write_text(design)
    (cd / "tasks.md").write_text(tasks)
    (cd / "specs" / "foo-cap" / "spec.md").write_text(spec)
    assert validate_change(cd) == []
