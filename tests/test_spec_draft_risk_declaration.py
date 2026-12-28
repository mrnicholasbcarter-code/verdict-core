"""A conservative admission tier is not a declaration by the merged design."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_merge_guard_guards import _scope
from tests.test_spec_draft_approval_gate import FILES, _call, _entry
from tests.test_spec_draft_gates import ACCEPT, _bundle
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.merge_guard import _merge_scope_guard
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.research import record_design_approval


@pytest.mark.parametrize(
    ("proposal", "tier", "risk"),
    [
        ("# No declaration", "high", "risk_undeclared"),
        ("Risk tier: low-ish", "high", "risk_undeclared"),
        ("Risk tier:\nlow", "high", "risk_undeclared"),
        ("Risk tier: low", "low", "low"),
        ("Risk tier: medium", "medium", "medium"),
        ("Risk tier: high", "high", "high"),
    ],
)
def test_merged_risk_through_approval_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proposal: str, tier: str, risk: str
) -> None:
    monkeypatch.setattr(sd, "_load_verified_intake", lambda root, issue, home: (_entry(), None))
    approval, problem = sd._require_approved_design(
        **_call(read_change_at_merge=lambda root, cid, sha: {**FILES, "proposal.md": proposal})
    )
    assert problem is None and approval is not None
    assert approval.risk_tier == tier
    scope = dict(_scope(), risk_tier=approval.risk_tier, approved_risk_tier=approval.risk_tier)
    assert (_merge_scope_guard(scope) is None) == (tier != "high")

    restored = sd._approval_from_dict(approval.to_dict())
    assert restored == approval
    port = sd._make_approval_poll_port(
        root=tmp_path,
        home=tmp_path,
        issue=42,
        change_id_resolver=lambda: approval.change_id,
        design_checker=lambda **kwargs: (restored, None),
    )
    result = port(SimpleNamespace())
    assert result is not None and result.event is StoryEvent.DESIGN_APPROVED
    assert result.evidence["risk"] == risk
    assert result.evidence.get("risk_tier") == (None if risk == "risk_undeclared" else risk)

    ledger = StageLedger(tmp_path, "story-risk")
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        record_design_approval(lease, result.evidence)
    approved = next(entry for entry in ledger.fold() if entry.kind == "design_approved")
    assert approved.fields["risk"] == risk


def test_split_line_cannot_admit_a_low_risk_draft() -> None:
    bundle = _bundle()
    proposal = bundle.proposal.replace("Risk tier: medium", "Risk tier:\nlow")
    refusal = sd._check_draft_size_and_shape(replace(bundle, proposal=proposal), ACCEPT)
    assert refusal is not None and refusal.status is sd._DraftStatus.SHAPE_INVALID
    assert sd._risk_tier_of(proposal) == "high"
