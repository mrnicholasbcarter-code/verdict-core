from __future__ import annotations

from pathlib import Path

import pytest

from verdict.context_pack import (
    ContextContractError,
    ContextPack,
    ContextPackCompiler,
    ContextPlan,
    ContextUnit,
)


def _pack() -> ContextPack:
    unit = ContextUnit(
        unit_id="source-1",
        slot_type="evidence",
        key="fact",
        content="observed fact",
        source_uri="repo://src/fact.py",
        source_digest="sha256:" + "a" * 64,
        revision="r1",
        trust="verified",
        authority="primary",
    )
    return ContextPackCompiler().compile_units(
        [unit], ContextPlan(plan_id="plan-1", candidate_id="run-1", token_budget=512)
    )


def test_pack_rejects_missing_or_stale_consumer_digest() -> None:
    pack = _pack()

    with pytest.raises(ContextContractError, match="expected digest"):
        pack.verify_for_consumption(None, consumer_role="worker")
    with pytest.raises(ContextContractError, match="digest mismatch"):
        pack.verify_for_consumption("sha256:" + "0" * 64, consumer_role="worker")


def test_pack_consumption_receipt_binds_role_digest_and_sources() -> None:
    pack = _pack()

    receipt = pack.verify_for_consumption(pack.digest, consumer_role="reviewer")

    assert receipt["pack_digest"] == pack.digest
    assert receipt["consumer_role"] == "reviewer"
    assert receipt["source_refs"] == ["repo://src/fact.py"]


def test_reviewer_pack_excludes_author_conclusion_units() -> None:
    author_conclusion = ContextUnit(
        unit_id="author-summary",
        slot_type="evidence",
        key="author_conclusion",
        content="AUTHOR_CONCLUSION: the change is safe",
        source_uri="run://author/summary",
        source_digest="sha256:" + "b" * 64,
        trust="unverified",
        authority="author",
    )
    evidence = ContextUnit(
        unit_id="evidence",
        slot_type="evidence",
        key="changed_behavior",
        content="The parser now rejects invalid records.",
        source_uri="repo://src/parser.py",
        source_digest="sha256:" + "c" * 64,
        trust="verified",
        authority="primary",
    )
    plan = ContextPlan(plan_id="review-plan", candidate_id="reviewer", token_budget=512)
    pack = ContextPackCompiler().compile_units([author_conclusion, evidence], plan)

    reviewer_pack = pack.for_consumer("reviewer")

    assert "AUTHOR_CONCLUSION" not in reviewer_pack.compiled_prompt
    assert tuple(unit.unit_id for unit in reviewer_pack.units) == ("evidence",)


def test_reviewer_context_filters_author_summary_fields() -> None:
    from verdict.orchestration.review import _filter_author_conclusions

    filtered = _filter_author_conclusions(
        "Changed files: parser.py\nAUTHOR_CONCLUSION: safe to merge\n"
        "author_summary: all checks passed\nIndependent facts: parser rejects malformed input"
    )

    assert "safe to merge" not in filtered
    assert "all checks passed" not in filtered
    assert "Changed files: parser.py" in filtered
    assert "Independent facts: parser rejects malformed input" in filtered


def test_research_basis_records_consumption_in_story_ledger(tmp_path: Path) -> None:
    from verdict.story_lifecycle.ledger import StageLedger
    from verdict.story_lifecycle.research import ResearchBasis

    pack = _pack()
    ledger = StageLedger(tmp_path, "story-provenance")
    basis = ResearchBasis(ledger)

    basis.record_context_consumption(
        pack,
        expected_digest=pack.digest,
        consumer_role="worker",
        run_id="run-1",
        story_id="story-provenance",
        fence=1,
    )

    entry = ledger.fold()[-1]
    assert entry.kind == "context_consumed"
    assert entry.fields["pack_digest"] == pack.digest
    assert entry.fields["consumer_role"] == "worker"
    assert entry.fields["run_id"] == "run-1"
    assert entry.fields["story_id"] == "story-provenance"


def test_planner_rejects_stale_prepared_context_before_hydration(tmp_path: Path) -> None:
    from verdict.orchestration.contracts import NodeKind, WorkNode
    from verdict.orchestration.planner import hydrate_node_prompt
    from verdict.orchestration.worker_context import WorkerContext

    pack = _pack()
    context = WorkerContext(
        text=pack.compiled_prompt,
        pack=pack,
        budget_source="test",
        omissions=(),
        pack_digest="sha256:" + "0" * 64,
    )
    node = WorkNode(node_id="node-1", objective="inspect", kind=NodeKind.RESEARCH)

    with pytest.raises(ContextContractError, match="digest mismatch"):
        hydrate_node_prompt(node, repo=tmp_path, goal="inspect", prepared_context=context)


def test_worker_consumption_evidence_rejects_stale_pack_digest() -> None:
    from verdict.orchestration.worker_context import WorkerContext, WorkerPrompt

    pack = _pack()
    context = WorkerContext("observed fact", pack, "test", (), pack_digest="sha256:" + "0" * 64)
    prompt = WorkerPrompt("observed fact", context, 10, 40)

    with pytest.raises(ContextContractError, match="digest mismatch"):
        prompt.evidence()


def test_worker_consumption_evidence_contains_receipt_fields() -> None:
    from verdict.orchestration.worker_context import WorkerContext, WorkerPrompt

    pack = _pack()
    prompt = WorkerPrompt(
        pack.compiled_prompt, WorkerContext(pack.compiled_prompt, pack, "test", ()), 10, 40
    )

    evidence = prompt.evidence()

    assert evidence["pack_digest"] == pack.digest
    assert evidence["consumer_role"] == "worker"
    assert evidence["source_refs"] == ["repo://src/fact.py"]
