"""READY recompute, review coverage adapter, repair lineage, risk and drift."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from verdict.orchestration.contracts import ReviewResult
from verdict.story_lifecycle.github_surface import assert_lifecycle_surface, command_is_allowed
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.readiness import recompute_ready
from verdict.story_lifecycle.repair_lineage import walk_repair_lineage
from verdict.story_lifecycle.review_coverage import ReviewCoverageAdapter

HEAD = "f" * 40
BASE = "a" * 40


def _raw(path: Path, *, head: str = HEAD, selected=None, completed=None, shape: str = "ocr") -> str:
    selected = selected if selected is not None else ["pkg/a.py"]
    completed = completed if completed is not None else ["pkg/a.py"]
    if shape == "ocr":
        payload = {
            "head": head,
            "manifest": {"coverage": {"selected": selected, "completed": completed}},
        }
    else:
        payload = {"files": selected}
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    path.write_bytes(raw)
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def test_coverage_adapter_accepts_supported_equal_sets(tmp_path: Path) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path)
    coverage = ReviewCoverageAdapter().read(str(path), expected_digest=digest, expected_head=HEAD)
    assert coverage is not None
    assert coverage.selected_files == coverage.completed_files == ("pkg/a.py",)
    assert coverage.head == HEAD


@pytest.mark.parametrize(
    "kwargs",
    [
        {"shape": "other"},
        {"selected": [], "completed": []},
        {"selected": ["a.py", "b.py"], "completed": ["a.py"]},
        {"head": "e" * 40},
    ],
)
def test_coverage_adapter_rejects_unsupported_or_mismatched(tmp_path: Path, kwargs: dict) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path, **kwargs)
    expected_head = HEAD
    assert (
        ReviewCoverageAdapter().read(str(path), expected_digest=digest, expected_head=expected_head)
        is None
    )


def test_coverage_adapter_rejects_unreadable_and_digest_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path)
    adapter = ReviewCoverageAdapter()
    assert (
        adapter.read(str(tmp_path / "missing.json"), expected_digest=digest, expected_head=HEAD)
        is None
    )
    assert (
        adapter.read(str(path), expected_digest="sha256:" + ("0" * 64), expected_head=HEAD) is None
    )


def test_coverage_adapter_does_not_read_review_result_attributes() -> None:
    source = Path("verdict/story_lifecycle/review_coverage.py").read_text(encoding="utf-8")
    assert "selected_files" in source
    assert "raw_ref" in source or "raw" in source
    assert not hasattr(ReviewResult, "selected_files")
    assert "coverage" not in getattr(ReviewResult, "__dataclass_fields__", {})


def test_github_surface_allows_wip_and_forbids_merge_and_issues() -> None:
    assert command_is_allowed(["gh", "pr", "create", "--title", "x"])
    assert command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "wip"])
    assert not command_is_allowed(["gh", "pr", "merge", "1"])
    assert not command_is_allowed(["gh", "issue", "create", "--title", "x"])
    assert not command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "acceptance-red"])
    with pytest.raises(ValueError, match="github_surface_violation"):
        assert_lifecycle_surface([["gh", "pr", "merge", "1"]])


def test_repair_lineage_walks_observed_links(tmp_path: Path) -> None:
    delivery = "1" * 40
    repaired = "2" * 40
    record = {
        "schema": "verdict.ci-repair/v1",
        "head_sha": repaired,
        "attempts": 1,
        "attempts_cap": 2,
        "attempt_state": "idle",
        "reruns": 0,
        "reruns_cap": 2,
        "deadline": "2026-12-28T00:00:00Z",
        "records": [
            {
                "head": delivery,
                "parent": "",
                "origin": "delivery",
                "tree_digest": "sha256:" + ("a" * 64),
                "attempt": 0,
                "state": "observed",
            },
            {
                "head": repaired,
                "parent": delivery,
                "origin": "loop_fix",
                "tree_digest": "sha256:" + ("b" * 64),
                "attempt": 1,
                "state": "observed",
            },
        ],
    }
    raw = (json.dumps(record, sort_keys=True) + "\n").encode()
    (tmp_path / "ci_repair.json").write_bytes(raw)
    (tmp_path / "ci_repair.sha256").write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired)
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head="3" * 40) is None


def test_recompute_ready_requires_coverage_and_pass(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-ready")
    ledger.append(
        "run_sealed",
        {
            "integration_commit": HEAD,
            "receipt_digest": "sha256:" + ("c" * 64),
            "events_digest": "sha256:" + ("d" * 64),
        },
        fence=1,
    )
    ready, reason = recompute_ready(
        ledger=ledger,
        run_dir=tmp_path,
        repository="acme/widgets",
        live_head=HEAD,
        checks={"state": "green", "head_sha": HEAD},
    )
    assert ready is False
    assert reason == "evidence_missing"
