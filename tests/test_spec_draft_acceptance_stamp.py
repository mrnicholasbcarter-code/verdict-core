"""Verdict stamps exact intake acceptance_check verbatim into proposal before gates (#1271)."""

import json
from dataclasses import replace

from tests import test_spec_draft_orchestration as orch_t
from tests.test_spec_draft_gates import _valid_texts
from verdict.orchestration import spec_draft as sd


def test_draft_spec_stamps_exact_acceptance_when_model_paraphrases(tmp_path) -> None:
    repo = orch_t._repo(tmp_path)
    entry = orch_t._entry()
    texts = _valid_texts()
    # Model proposal deliberately paraphrases acceptance instead of quoting verbatim.
    texts["proposal"] = (
        "# Proposal: sample\n\n## Why\nW\n\n## What Changes\nC\n\n## Capabilities\n\n- `foo-cap`: x.\n\n## Impact\nI\n\nRisk tier: medium\n"
    )
    parsed, p = sd._parse_draft_output(json.dumps(texts))
    assert parsed is not None and p is None
    assert entry.decision["sections"]["acceptance_check"] not in parsed.proposal

    kw = orch_t._base_kwargs(entry)
    kw["draft_call"] = lambda prompt, budget: (parsed, None)
    kw["builder_call"] = lambda b: '{"blocking":[]}'
    kw["reviewer_call"] = lambda r, b: orch_t._pass_review(r, b)
    out = sd._draft_spec(root=repo, home=tmp_path / "h", issue=orch_t.ISSUE, publish=False, **kw)
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL, (out.status, out.detail)


def test_real_saved_model_output_passes_shape_after_stamp(tmp_path) -> None:
    entry = orch_t._entry()
    data, _ = sd._extract_draft_input(entry)
    b, _ = sd._parse_draft_output(json.dumps(_valid_texts()))
    assert b is not None
    stamped = sd._with_verbatim_acceptance(b, data.acceptance_check)
    assert data.acceptance_check in stamped.proposal
    # Over-limit proposal still refused by size gate after stamping.
    big = replace(stamped, proposal=stamped.proposal + ("x" * 13000))
    assert sd._check_draft_size_and_shape(big, data.acceptance_check) is not None
