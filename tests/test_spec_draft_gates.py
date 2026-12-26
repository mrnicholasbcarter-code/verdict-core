"""Output and size/shape gate tests for story spec drafting (#1271 tasks 2.2-2.3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import spec_draft as sd

ACCEPT = "The widget check passes."


def _valid_texts() -> dict[str, Any]:
    proposal = (
        "# Proposal: sample\n\n## Why\nReason text.\n\n## What Changes\nChange list.\n\n"
        "## Capabilities\n\n### New Capabilities\n- `foo-cap`: one capability.\n\n"
        "## Impact\nKNOWN: draft. INFERRED: none. NOT AVAILABLE: proof.\n\n"
        f"Risk tier: medium\n\nAcceptance: {ACCEPT}\n\n## Acceptance Criteria\n- Passes.\n"
    )
    design = (
        "# Design: sample\n\n## Context\nContext text.\n\n## Goals / Non-Goals\nGoals text.\n\n"
        "## Decisions\n1. Keep one owner.\n\n## Risks / Trade-offs\nRisk text.\n\n"
        "## Security / trust implications\nFail closed.\n\n"
        "## Routing / context / memory implications\nExisting routing.\n\n"
        "## Migration / rollback\nStop on error.\n\n## ADR impact\nNone.\n"
    )
    tasks = (
        "# Tasks\n\n## 1. Work\n- [ ] 1.1 Implement unit piece.\n"
        f"- [ ] (post-merge) 1.2 Run acceptance: {ACCEPT}\n"
    )
    spec = (
        "# Spec Delta: Foo\n\n## ADDED Requirements\n\n"
        "### Requirement: Works\n\nIt works.\n\n"
        "#### Scenario: ok\n- **WHEN** run\n- **THEN** pass\n"
    )
    return {
        "proposal": proposal,
        "design": design,
        "tasks": tasks,
        "specs": [{"capability": "foo-cap", "content": spec}],
    }


def _payload() -> str:
    return json.dumps(_valid_texts())


def _bundle() -> Any:
    bundle, problem = sd._parse_draft_output(_payload())
    assert bundle is not None and problem is None
    return bundle


def test_valid_output_parses_to_fixed_paths_without_writing(tmp_path: Path) -> None:
    bundle, problem = sd._parse_draft_output(_payload())
    assert bundle is not None and problem is None
    files = bundle.files()
    assert set(files) == {"proposal.md", "design.md", "tasks.md", "specs/foo-cap/spec.md"}
    assert files["proposal.md"] == bundle.proposal.encode("utf-8")
    assert list(tmp_path.iterdir()) == []


def test_invalid_json_is_draft_unparseable_and_writes_nothing(tmp_path: Path) -> None:
    bundle, problem = sd._parse_draft_output("{broken json")
    assert (
        bundle is None
        and problem is not None
        and problem.status is sd._DraftStatus.DRAFT_UNPARSEABLE
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(extra="bad"),
        lambda d: d.pop("design"),
        lambda d: d.update(proposal=123),
        lambda d: d["specs"][0].update(extra="bad"),
        lambda d: d["specs"][0].pop("content"),
        lambda d: d["specs"][0].update(capability=5),
        lambda d: d.update(specs=[]),
    ],
)
def test_unknown_missing_or_wrong_typed_keys_rejected(mutate: Any) -> None:
    raw_dict = _valid_texts()
    mutate(raw_dict)
    bundle, problem = sd._parse_draft_output(json.dumps(raw_dict))
    assert (
        bundle is None and problem is not None and problem.status is sd._DraftStatus.SHAPE_INVALID
    )


@pytest.mark.parametrize("cap", ["Bad_Name", "a", "-lead", "x" * 42, "two--under_x", "has space"])
def test_capability_name_pattern_rejects_bad_names(cap: str) -> None:
    d = _valid_texts()
    d["specs"][0]["capability"] = cap
    bundle, problem = sd._parse_draft_output(json.dumps(d))
    assert (
        bundle is None and problem is not None and problem.status is sd._DraftStatus.SHAPE_INVALID
    )


def test_capability_name_boundaries_and_duplicate_names() -> None:
    for cap in ("ab", "a" * 41):
        d = _valid_texts()
        d["specs"][0]["capability"] = cap
        b, p = sd._parse_draft_output(json.dumps(d))
        assert b is not None and p is None
    d = _valid_texts()
    d["specs"] = [
        {"capability": "foo-cap", "content": "a"},
        {"capability": "foo-cap", "content": "b"},
    ]
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is None and p is not None and p.status is sd._DraftStatus.SHAPE_INVALID


@pytest.mark.parametrize("bad", ["\u200bhidden", "\u202eoverride", "bell\x07here"])
def test_hidden_characters_rejected(bad: str) -> None:
    d = _valid_texts()
    d["design"] += "\n" + bad + "\n"
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is None and p is not None and p.status is sd._DraftStatus.SHAPE_INVALID


def test_html_comment_rejected() -> None:
    d = _valid_texts()
    d["tasks"] += "\n<!-- hidden instructions -->\n"
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is None and p is not None and p.status is sd._DraftStatus.SHAPE_INVALID


@pytest.mark.parametrize("kw", ["Fixes #12", "closes #1", "RESOLVES #99"])
def test_closing_keywords_rejected_but_normal_prose_allowed(kw: str) -> None:
    d = _valid_texts()
    d["tasks"] += "\n" + kw + "\n"
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is None and p is not None and p.status is sd._DraftStatus.SHAPE_INVALID
    d2 = _valid_texts()
    d2["proposal"] += "\nThis closes the loop for operators.\n"
    b2, p2 = sd._parse_draft_output(json.dumps(d2))
    assert b2 is not None and p2 is None


def test_secret_text_would_change_is_secret_in_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sd, "redact_text", lambda value: str(value).replace("TOPSECRET", "[redacted]")
    )
    d = _valid_texts()
    d["proposal"] += "\ncredential=TOPSECRET\n"
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is None and p is not None and p.status is sd._DraftStatus.SECRET_IN_DRAFT


@pytest.mark.parametrize(
    "link", ["../other/spec.md", "../../outside.md", "/absolute.md", "a/../../outside.md"]
)
def test_relative_link_leaving_change_directory_rejected(link: str) -> None:
    d = _valid_texts()
    d["design"] += f"\n[bad]({link})\n"
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is None and p is not None and p.status is sd._DraftStatus.SHAPE_INVALID


def test_safe_relative_and_external_links_allowed() -> None:
    d = _valid_texts()
    d["design"] += (
        "\n[spec](specs/foo-cap/spec.md) [self](./design.md#decisions) [web](https://example.com/x)\n"
    )
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is not None and p is None


def test_named_size_constants_match_design() -> None:
    assert sd._PROPOSAL_LIMIT_BYTES == 12 * 1024
    assert sd._DESIGN_LIMIT_BYTES == 30 * 1024
    assert sd._TASKS_LIMIT_BYTES == 16 * 1024
    assert sd._SPEC_LIMIT_BYTES == 20 * 1024
    assert sd._TOTAL_LIMIT_BYTES == 80 * 1024
    assert sd._TASKS_LIMIT_COUNT == 30
    assert sd._SPECS_LIMIT_COUNT == 3
    assert sd._DECISIONS_LIMIT_COUNT == 12


def _pad_text(text: str, target_bytes: int) -> str:
    pad = target_bytes - len(text.encode("utf-8"))
    assert pad >= 0
    return text + ("x" * pad)


def test_byte_ceilings_at_boundary_and_plus_one() -> None:
    for field_name, limit in (
        ("proposal", sd._PROPOSAL_LIMIT_BYTES),
        ("design", sd._DESIGN_LIMIT_BYTES),
        ("tasks", sd._TASKS_LIMIT_BYTES),
    ):
        d = _valid_texts()
        d[field_name] = _pad_text(d[field_name], limit)
        b_at, p0 = sd._parse_draft_output(json.dumps(d))
        assert b_at is not None and p0 is None
        assert sd._check_draft_size_and_shape(b_at, ACCEPT) is None, field_name
        d[field_name] = _pad_text(d[field_name], limit + 1)
        b_over, _ = sd._parse_draft_output(json.dumps(d))
        out = sd._check_draft_size_and_shape(b_over, ACCEPT)
        assert out is not None and out.status is sd._DraftStatus.OVERSIZE, field_name

    spec_limit = sd._SPEC_LIMIT_BYTES
    d = _valid_texts()
    d["specs"][0]["content"] = _pad_text(d["specs"][0]["content"], spec_limit)
    b_at, _ = sd._parse_draft_output(json.dumps(d))
    assert sd._check_draft_size_and_shape(b_at, ACCEPT) is None
    d["specs"][0]["content"] = _pad_text(d["specs"][0]["content"], spec_limit + 1)
    b_over, _ = sd._parse_draft_output(json.dumps(d))
    out = sd._check_draft_size_and_shape(b_over, ACCEPT)
    assert out is not None and out.status is sd._DraftStatus.OVERSIZE


def test_total_ceiling_and_count_limits_at_boundaries() -> None:
    # 12 + 30 + 16 + 11 + 11 = 80 KiB with every per-file limit respected.
    d = _valid_texts()
    d["proposal"] = _pad_text(d["proposal"], sd._PROPOSAL_LIMIT_BYTES)
    d["design"] = _pad_text(d["design"], sd._DESIGN_LIMIT_BYTES)
    d["tasks"] = _pad_text(d["tasks"], sd._TASKS_LIMIT_BYTES)
    second = "foo-two"
    d["specs"][0]["content"] = _pad_text(d["specs"][0]["content"], 11 * 1024)
    d["specs"].append(
        {
            "capability": second,
            "content": _pad_text("# Spec Delta: Two\n\n### Requirement: R\n\ntext\n", 11 * 1024),
        }
    )
    b_at, _ = sd._parse_draft_output(json.dumps(d))
    assert sum(len(v) for v in b_at.files().values()) == sd._TOTAL_LIMIT_BYTES
    assert sd._check_draft_size_and_shape(b_at, ACCEPT) is None
    d["specs"][1]["content"] = _pad_text(d["specs"][1]["content"], 11 * 1024 + 1)
    b_over, _ = sd._parse_draft_output(json.dumps(d))
    out = sd._check_draft_size_and_shape(b_over, ACCEPT)
    assert out is not None and out.status is sd._DraftStatus.OVERSIZE

    for count, ok in ((30, True), (31, False)):
        t = (
            "# Tasks\n\n## 1. Work\n"
            + "".join(f"- [ ] 1.{i} step\n" for i in range(1, count))
            + f"- [ ] (post-merge) 2.1 {ACCEPT}\n"
        )
        dd = _valid_texts()
        dd["tasks"] = t
        b, _ = sd._parse_draft_output(json.dumps(dd))
        result = sd._check_draft_size_and_shape(b, ACCEPT)
        assert (result is None) is ok, count

    for n, ok in ((3, True), (4, False)):
        dd = _valid_texts()
        base_spec = dd["specs"][0]["content"]
        dd["specs"] = [{"capability": f"cap-{i}", "content": base_spec} for i in range(n)]
        b, _ = sd._parse_draft_output(json.dumps(dd))
        result = sd._check_draft_size_and_shape(b, ACCEPT)
        assert (result is None) is ok, n

    for n, ok in ((12, True), (13, False)):
        design = (
            "# Design\n\n## Context\nC\n\n## Goals / Non-Goals\nG\n\n## Decisions\n"
            + "".join(f"{i}. Decision {i}\n" for i in range(1, n + 1))
            + "\n## Risks / Trade-offs\nR\n\n## Security / trust implications\nS\n"
            "## Routing / context / memory implications\nM\n\n## Migration / rollback\nB\n\n## ADR impact\nA\n"
        )
        dd = _valid_texts()
        dd["design"] = design
        b, _ = sd._parse_draft_output(json.dumps(dd))
        result = sd._check_draft_size_and_shape(b, ACCEPT)
        assert (result is None) is ok, n


def test_existing_changes_fit_size_ceilings() -> None:
    root = Path(__file__).resolve().parents[1] / "openspec" / "changes"
    for cid in ("verdict-deliver", "issue-1461-bounded-worker-reroute"):
        d = root / cid
        files = {name: (d / name).read_bytes() for name in ("proposal.md", "design.md", "tasks.md")}
        for spec_file in (d / "specs").glob("*/spec.md"):
            files[f"specs/{spec_file.parent.name}/spec.md"] = spec_file.read_bytes()
        assert sd._check_draft_sizes(files) is None, cid


@pytest.mark.parametrize(
    "field_name,needle",
    [
        ("proposal", "## Impact"),
        ("design", "## Risks / Trade-offs"),
        ("design", "## Security / trust implications"),
        ("tasks", "## 1."),
        ("proposal", ACCEPT),
        ("proposal", "Risk tier:"),
        ("tasks", "(post-merge)"),
    ],
)
def test_shape_requires_headings_acceptance_risk_and_post_merge(
    field_name: str, needle: str
) -> None:
    d = _valid_texts()
    d[field_name] = d[field_name].replace(needle, "removed-marker")
    b, p = sd._parse_draft_output(json.dumps(d))
    assert b is not None and p is None
    out = sd._check_draft_size_and_shape(b, ACCEPT)
    assert out is not None and out.status is sd._DraftStatus.SHAPE_INVALID, needle


def test_shape_rejects_misplaced_marker_even_with_a_valid_one() -> None:
    d = _valid_texts()
    d["tasks"] += "- [ ] 4.6 (post-merge) Verify rollout\n"
    bundle, _ = sd._parse_draft_output(json.dumps(d))
    assert bundle is not None
    result = sd._check_draft_size_and_shape(bundle, ACCEPT)
    assert result is not None and result.status is sd._DraftStatus.SHAPE_INVALID


def test_valid_bundle_passes_full_size_and_shape() -> None:
    assert sd._check_draft_size_and_shape(_bundle(), ACCEPT) is None
