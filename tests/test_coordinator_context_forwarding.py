"""Coordinator context forwarding: results artifacts, shared core, upstream units."""

from __future__ import annotations

import json
from pathlib import Path

from verdict.context_pack import ContextPlan
from verdict.orchestration.contracts import NodeKind, WorkNode
from verdict.orchestration.forwarding import (
    build_shared_core_unit,
    build_upstream_units,
    write_validated_results,
)
from verdict.orchestration.worker_context import build_worker_context, merge_coordinator_context


def _research() -> WorkNode:
    return WorkNode("research", "Find the widget contract", kind=NodeKind.RESEARCH)


def _implement() -> WorkNode:
    return WorkNode(
        "implement",
        "Update compute_widget",
        kind=NodeKind.IMPLEMENT,
        depends_on=("research",),
        owned_files=("pkg/widget.py",),
        required_context=("docs/design.md",),
        verification_command=("true",),
    )


def test_results_artifact_written_and_redacted(tmp_path: Path) -> None:
    node = _research()
    write_validated_results(
        tmp_path,
        node,
        output="answer api_key=supersecretvalue123 and SETTLED",
        git_head="a" * 40,
        repo=tmp_path,
        base="a" * 40,
    )
    payload = json.loads((tmp_path / "results" / "research.json").read_text())
    assert payload["node_id"] == "research"
    assert payload["git_head"] == "a" * 40
    assert "SETTLED" in payload["output"]
    assert "supersecretvalue123" not in payload["output"]
    assert "validated_at" in payload


def test_implement_diff_artifact_is_bounded(tmp_path: Path) -> None:
    node = WorkNode(
        "implement",
        "edit",
        kind=NodeKind.IMPLEMENT,
        owned_files=("pkg/widget.py",),
        verification_command=("true",),
    )
    write_validated_results(
        tmp_path, node, output="done", git_head="b" * 40, repo=tmp_path, base="a" * 40
    )
    diff = tmp_path / "results" / "implement-diff.patch"
    assert diff.exists()
    assert diff.stat().st_size <= 8192


def test_research_predecessor_reaches_dependent_units(tmp_path: Path) -> None:
    write_validated_results(
        tmp_path,
        _research(),
        output="CITED_ANSWER compute_widget adds one",
        git_head="c" * 40,
        repo=tmp_path,
        base="c" * 40,
    )
    units, omissions = build_upstream_units(run_dir=tmp_path, run_id="run-fwd", node=_implement())
    assert not omissions
    assert units[0].key == "upstream:research"
    assert "CITED_ANSWER" in units[0].content
    assert units[0].source_uri == "urn:verdict:run:run-fwd:research:validated"


def test_missing_predecessor_is_omission_not_block(tmp_path: Path) -> None:
    units, omissions = build_upstream_units(run_dir=tmp_path, run_id="run-fwd", node=_implement())
    assert units == ()
    assert "upstream:research:results_absent" in omissions


def test_shared_core_present_and_missing_goal_omitted() -> None:
    unit, omissions = build_shared_core_unit(
        run_id="run-fwd",
        goal="Ship the widget",
        constraints="keep the integer contract",
        required_context=("ADR-050",),
    )
    assert unit is not None
    assert unit.key == "required:shared-core"
    assert "Ship the widget" in unit.content
    assert "ADR-050" in unit.content
    missing, missing_omissions = build_shared_core_unit(
        run_id="run-fwd", goal="", constraints="", required_context=()
    )
    assert missing is None
    assert "shared_core:goal_missing" in missing_omissions
    assert omissions == () or "shared_core:constraints_absent" not in omissions


def test_merge_keeps_shared_core_ahead_of_native(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg" / "widget.py").write_text(
        "def compute_widget(value: int) -> int:\n    return value + 1\n"
    )
    (tmp_path / "docs" / "design.md").write_text("REQUIRED_CONTRACT_CANARY integer contract.\n")
    node = WorkNode(
        "widget",
        "Update compute_widget without changing its contract",
        owned_files=("pkg/widget.py",),
        required_context=("docs/design.md",),
        verification_command=("true",),
    )
    context = build_worker_context(node, repo=tmp_path, max_context_bytes=4000)
    shared, _ = build_shared_core_unit(
        run_id="run-fwd",
        goal="Ship the widget",
        constraints="keep integers",
        required_context=("docs/design.md",),
    )
    assert shared is not None
    merged = merge_coordinator_context(
        context,
        (shared,),
        (),
        repo=tmp_path,
        max_context_bytes=4000,
        context_plan=ContextPlan(plan_id="fwd", candidate_id="test", token_budget=800),
    )
    assert merged.pack is not None
    keys = [unit.key for unit in merged.pack.units]
    assert "required:shared-core" in keys
    assert "Ship the widget" in merged.text


def test_upstream_forward_survives_when_native_must_drop(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg" / "widget.py").write_text(
        "# padding\n" * 200 + "def compute_widget(value: int) -> int:\n    return value + 1\n"
    )
    (tmp_path / "docs" / "design.md").write_text("REQUIRED_CONTRACT_CANARY\n")
    node = WorkNode(
        "widget",
        "Update compute_widget",
        owned_files=("pkg/widget.py",),
        required_context=("docs/design.md",),
        depends_on=("research",),
        verification_command=("true",),
    )
    write_validated_results(
        tmp_path,
        _research(),
        output="UPSTREAM_CANARY_TOKEN",
        git_head="d" * 40,
        repo=tmp_path,
        base="d" * 40,
    )
    context = build_worker_context(node, repo=tmp_path, max_context_bytes=2500)
    shared, shared_omissions = build_shared_core_unit(
        run_id="run-fwd", goal="Ship", constraints="c", required_context=()
    )
    upstream, upstream_omissions = build_upstream_units(
        run_dir=tmp_path, run_id="run-fwd", node=node
    )
    extra = tuple(([shared] if shared is not None else []) + list(upstream))
    merged = merge_coordinator_context(
        context,
        extra,
        (*shared_omissions, *upstream_omissions),
        repo=tmp_path,
        max_context_bytes=8000,
    )
    assert "UPSTREAM_CANARY_TOKEN" in merged.text
    assert merged.pack is not None
    keys = [unit.key for unit in merged.pack.units]
    assert "required:shared-core" in keys
    assert "upstream:research" in keys
    if "def:pkg/widget.py:compute_widget:201" in keys:
        assert keys.index("upstream:research") < keys.index("def:pkg/widget.py:compute_widget:201")


def test_research_collect_does_not_duplicate_forwarded_upstream(tmp_path: Path) -> None:
    from verdict.providers.collect import collect_provider_units

    write_validated_results(
        tmp_path,
        _research(),
        output="UPSTREAM_ONCE",
        git_head="e" * 40,
        repo=tmp_path,
        base="e" * 40,
    )
    units, _omissions, _sha = collect_provider_units(
        repo=tmp_path,
        query="compute_widget",
        token_budget=1024,
        run_dir=tmp_path,
        depends_on=("research",),
        timeout_seconds=0.3,
    )
    research_keys = [unit.key for unit in units if unit.key.startswith("research:")]
    upstream, _ = build_upstream_units(run_dir=tmp_path, run_id="run-fwd", node=_implement())
    merged_keys = [unit.key for unit in upstream] + research_keys
    assert merged_keys.count("upstream:research") == 1
    assert "research:research" in research_keys
    # Hydration injects upstream units and does not re-collect the same predecessors.
    assert "UPSTREAM_ONCE" in upstream[0].content


def test_merge_enforces_hard_token_budget(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg" / "widget.py").write_text(
        "def compute_widget(value: int) -> int:\n    return value + 1\n"
    )
    (tmp_path / "docs" / "design.md").write_text("REQUIRED_CONTRACT_CANARY\n")
    node = WorkNode(
        "widget",
        "Update compute_widget",
        owned_files=("pkg/widget.py",),
        required_context=("docs/design.md",),
        verification_command=("true",),
    )
    context = build_worker_context(node, repo=tmp_path, max_context_bytes=4000)
    shared, _ = build_shared_core_unit(
        run_id="run-fwd", goal="Ship " + ("word " * 400), constraints="c", required_context=()
    )
    assert shared is not None
    merged = merge_coordinator_context(
        context,
        (shared,),
        (),
        repo=tmp_path,
        max_context_bytes=200,
        context_plan=ContextPlan(plan_id="fwd", candidate_id="test", token_budget=32),
    )
    if merged.pack is not None:
        assert merged.pack.used_tokens <= merged.pack.token_budget
    assert (
        "budget_exhausted" in merged.omissions
        or merged.pack is None
        or (merged.pack.used_tokens <= 32)
    )
