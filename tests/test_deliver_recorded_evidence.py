from __future__ import annotations

import json
from pathlib import Path

import pytest

from verdict.orchestration import deliver_service as ds

GOOD = ds._DeliveryEvidence(
    repository="acme/repo",
    pr_url="https://github.com/acme/repo/pull/7",
    head_sha="a" * 40,
    reviewer_route="ocr",
    reviewer_family="cx",
    review_status="PASS",
    review_digest="sha256:" + "b" * 64,
    checks=({"name": "ci", "status": "completed", "conclusion": "success"},),
    collected_at="2026-12-24T00:00:00Z",
    ci_polls=1,
)


@pytest.mark.parametrize(
    "change",
    [
        {"review_digest": "sha256:" + "z" * 64},
        {"review_digest": "sha256:" + "a" * 63},
        {"reviewer_family": ""},
        {"collected_at": ""},
        {"checks": ()},
        {"checks": ({"name": "", "status": "completed", "conclusion": "success"},)},
        {"checks": ({"name": "ci", "status": "queued", "conclusion": "success"},)},
    ],
)
def test_recorded_evidence_requires_complete_valid_review_and_checks(
    change: dict[str, object],
) -> None:
    evidence = GOOD.__class__(**{**GOOD.__dict__, **change})
    assert not ds._evidence_valid_for(
        evidence, repository="acme/repo", pr_url=GOOD.pr_url, head_sha=GOOD.head_sha
    )


def test_reader_rejects_malformed_review_digest(tmp_path: Path) -> None:
    payload = GOOD.to_dict()
    payload["review_digest"] = "sha256:" + "g" * 64
    (tmp_path / ds.EVIDENCE_FILE).write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="review_digest"):
        ds._read_delivery_evidence(tmp_path)


def test_good_recorded_evidence_remains_adoptable() -> None:
    assert ds._evidence_valid_for(
        GOOD, repository=GOOD.repository, pr_url=GOOD.pr_url, head_sha=GOOD.head_sha
    )
