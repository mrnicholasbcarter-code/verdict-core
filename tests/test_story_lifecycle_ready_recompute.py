"""READY recompute, review coverage adapter, repair lineage, risk and drift."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.contracts import ReviewResult
from verdict.orchestration.deliver_service import (
    DeliveryRecord,
    _DeliveryEvidence,
    _write_delivery_evidence,
    write_delivery_record,
)
from verdict.story_lifecycle.github_surface import assert_lifecycle_surface, command_is_allowed
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.readiness import recompute_ready
from verdict.story_lifecycle.repair_lineage import walk_repair_lineage
from verdict.story_lifecycle.review_coverage import _MAX_RAW_BYTES, ReviewCoverageAdapter

HEAD = "f" * 40
BASE = "a" * 40


def _raw(
    path: Path,
    *,
    head: str = HEAD,
    selected: list[str] | None = None,
    completed: list[str] | None = None,
    shape: str = "ocr",
) -> str:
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
    coverage = ReviewCoverageAdapter(root=tmp_path).read(
        str(path), expected_digest=digest, expected_head=HEAD
    )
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
def test_coverage_adapter_rejects_unsupported_or_mismatched(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path, **kwargs)
    expected_head = HEAD
    assert (
        ReviewCoverageAdapter(root=tmp_path).read(
            str(path), expected_digest=digest, expected_head=expected_head
        )
        is None
    )


def test_coverage_adapter_rejects_unreadable_and_digest_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path)
    adapter = ReviewCoverageAdapter(root=tmp_path)
    assert (
        adapter.read(str(tmp_path / "missing.json"), expected_digest=digest, expected_head=HEAD)
        is None
    )
    assert (
        adapter.read(str(path), expected_digest="sha256:" + ("0" * 64), expected_head=HEAD) is None
    )


def test_coverage_adapter_requires_trusted_root(tmp_path: Path) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path)
    assert (
        ReviewCoverageAdapter().read(str(path), expected_digest=digest, expected_head=HEAD) is None
    )


def test_coverage_adapter_rejects_paths_outside_trusted_root(tmp_path: Path) -> None:
    root = tmp_path / "trusted"
    root.mkdir()
    outside = tmp_path / "raw.json"
    digest = _raw(outside)
    adapter = ReviewCoverageAdapter(root=root)
    assert adapter.read(str(outside), expected_digest=digest, expected_head=HEAD) is None
    assert adapter.read("../raw.json", expected_digest=digest, expected_head=HEAD) is None
    assert adapter.read("sub/../../raw.json", expected_digest=digest, expected_head=HEAD) is None


def test_coverage_adapter_rejects_symlinked_components(tmp_path: Path) -> None:
    root = tmp_path / "trusted"
    root.mkdir()
    outside = tmp_path / "outside.json"
    digest = _raw(outside)
    link = root / "link.json"
    link.symlink_to(outside)
    adapter = ReviewCoverageAdapter(root=root)
    assert adapter.read(str(link), expected_digest=digest, expected_head=HEAD) is None

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    target = outside_dir / "raw.json"
    dir_digest = _raw(target)
    dir_link = root / "sub"
    dir_link.symlink_to(outside_dir)
    assert adapter.read("sub/raw.json", expected_digest=dir_digest, expected_head=HEAD) is None


def test_coverage_adapter_rejects_oversized_and_irregular_files(tmp_path: Path) -> None:
    import os

    big = tmp_path / "big.json"
    payload = b"x" * (_MAX_RAW_BYTES + 1)
    big.write_bytes(payload)
    adapter = ReviewCoverageAdapter(root=tmp_path)
    assert (
        adapter.read(
            str(big),
            expected_digest="sha256:" + hashlib.sha256(payload).hexdigest(),
            expected_head=HEAD,
        )
        is None
    )
    directory = tmp_path / "dir"
    directory.mkdir()
    assert (
        adapter.read(str(directory), expected_digest="sha256:" + ("0" * 64), expected_head=HEAD)
        is None
    )
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert (
        adapter.read(str(fifo), expected_digest="sha256:" + ("0" * 64), expected_head=HEAD) is None
    )


@pytest.mark.parametrize(
    "head",
    [
        "0x" + ("a" * 38),
        " " + ("a" * 39),
        "a" * 39,
        "a" * 41,
        ("a" * 19) + "_" + ("a" * 20),
        ("a" * 39) + "\n",
        ("A" * 39) + "+",
    ],
)
def test_coverage_adapter_rejects_non_strict_sha40(tmp_path: Path, head: str) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path, head=head)
    adapter = ReviewCoverageAdapter(root=tmp_path)
    assert adapter.read(str(path), expected_digest=digest, expected_head=head) is None


def test_coverage_adapter_uses_single_fd_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "raw.json"
    digest = _raw(path)

    def forbidden(self: Path) -> bytes:
        raise AssertionError("Path.read_bytes must not be used after opening")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    coverage = ReviewCoverageAdapter(root=tmp_path).read(
        str(path), expected_digest=digest, expected_head=HEAD
    )
    assert coverage is not None


def test_coverage_adapter_does_not_read_review_result_attributes() -> None:
    import ast

    forbidden = {"selected_files", "completed_files", "coverage"}
    for path in (
        Path("verdict/story_lifecycle/review_coverage.py"),
        Path("verdict/story_lifecycle/ready.py"),
    ):
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and "review" in node.value.id.lower()
            ):
                assert node.attr not in forbidden, (
                    f"{path}: forbidden read {node.value.id}.{node.attr}"
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and "review" in node.args[0].id.lower()
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                assert node.args[1].value not in forbidden, (
                    f"{path}: forbidden getattr({node.args[0].id}, {node.args[1].value!r})"
                )
    for field in forbidden:
        assert not hasattr(ReviewResult, field)
        assert field not in getattr(ReviewResult, "__dataclass_fields__", {})


def test_github_surface_allows_wip_and_forbids_merge_and_issues() -> None:
    assert command_is_allowed(["gh", "pr", "create", "--title", "x"])
    assert command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "wip"])
    assert command_is_allowed(["gh", "pr", "edit", "1", "--add-label=wip"])
    assert not command_is_allowed(["gh", "pr", "merge", "1"])
    assert not command_is_allowed(["/usr/bin/gh", "pr", "merge", "1"])
    assert not command_is_allowed(["gh", "api", "-X", "PUT", "repos/acme/widgets/pulls/99/merge"])
    assert not command_is_allowed(["gh", "pr", "edit", "99", "--add-label=foo"])
    assert not command_is_allowed(["gh", "pr", "edit", "99", "--remove-label=wip"])
    assert not command_is_allowed(["gh", "issue", "create", "--title", "x"])
    assert not command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "acceptance-red"])
    with pytest.raises(ValueError, match="github_surface_violation"):
        assert_lifecycle_surface([["gh", "pr", "merge", "1"]])


def test_repair_lineage_walks_observed_links(tmp_path: Path) -> None:
    delivery = "1" * 40
    repaired = "2" * 40

    def _write_repair(records: list[dict[str, object]]) -> None:
        record = {
            "schema": "verdict.ci-repair/v1",
            "head_sha": repaired,
            "attempts": 1,
            "attempts_cap": 2,
            "attempt_state": "idle",
            "reruns": 0,
            "reruns_cap": 2,
            "deadline": "2026-12-28T00:00:00Z",
            "records": records,
        }
        raw = (json.dumps(record, sort_keys=True) + "\n").encode()
        (tmp_path / "ci_repair.json").write_bytes(raw)
        (tmp_path / "ci_repair.sha256").write_text(
            "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
        )

    delivery_rec = {
        "head": delivery,
        "parent": "",
        "origin": "delivery",
        "tree_digest": "sha256:" + ("a" * 64),
        "attempt": 0,
        "state": "observed",
    }
    intended_rec = {
        "head": repaired,
        "parent": delivery,
        "origin": "loop_fix",
        "tree_digest": "sha256:" + ("b" * 64),
        "attempt": 1,
        "state": "intended",
    }
    observed_rec = {
        "head": repaired,
        "parent": delivery,
        "origin": "loop_fix",
        "tree_digest": "sha256:" + ("b" * 64),
        "attempt": 1,
        "state": "observed",
    }
    _write_repair([delivery_rec, intended_rec, observed_rec])
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired)
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head="3" * 40) is None
    # Negative: first repair edge without synthetic delivery node succeeds only with intended.
    _write_repair([intended_rec, observed_rec])
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired)
    # Negative: missing intended before observed must return None.
    _write_repair([delivery_rec, observed_rec])
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired) is None
    # Negative: misplaced intended after observed must return None.
    _write_repair([delivery_rec, observed_rec, intended_rec])
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired) is None
    # Negative: mismatched intended tree_digest must return None.
    _write_repair(
        [delivery_rec, {**intended_rec, "tree_digest": "sha256:" + ("f" * 64)}, observed_rec]
    )
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired) is None


def test_review_coverage_rejects_contradictory_heads_and_duplicates(tmp_path: Path) -> None:
    adapter = ReviewCoverageAdapter(root=tmp_path)
    other = "e" * 40
    contradictory = {
        "head": HEAD,
        "manifest": {"head_sha": other, "coverage": {"selected": ["a.py"], "completed": ["a.py"]}},
    }
    raw_bad = json.dumps(contradictory).encode("utf-8")
    p_bad = tmp_path / "bad_head.json"
    p_bad.write_bytes(raw_bad)
    assert (
        adapter.read(
            str(p_bad),
            expected_digest="sha256:" + hashlib.sha256(raw_bad).hexdigest(),
            expected_head=HEAD,
        )
        is None
    )

    duped = {
        "head": HEAD,
        "manifest": {
            "coverage": {"selected": ["a.py", "a.py", "b.py"], "completed": ["a.py", "b.py"]}
        },
    }
    raw_dup = json.dumps(duped).encode("utf-8")
    p_dup = tmp_path / "dup.json"
    p_dup.write_bytes(raw_dup)
    assert (
        adapter.read(
            str(p_dup),
            expected_digest="sha256:" + hashlib.sha256(raw_dup).hexdigest(),
            expected_head=HEAD,
        )
        is None
    )


def _repair_ready_inputs(
    tmp_path: Path, *, live_head: str, repair_head: str
) -> tuple[StageLedger, Path, str]:
    root = "f" * 40
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    receipt_digest = "sha256:" + ("c" * 64)
    events_digest = "sha256:" + ("d" * 64)
    ledger = StageLedger(tmp_path / "ledger", "story-ready")
    ledger.append(
        "run_sealed",
        {
            "integration_commit": root,
            "receipt_digest": receipt_digest,
            "events_digest": events_digest,
        },
        fence=1,
    )
    ledger.append(
        "transition",
        {
            "event": "repair_completed",
            "evidence": {
                "parent_head": root,
                "new_head": repair_head,
                "head_sha": repair_head,
                "pushed": True,
            },
        },
        fence=1,
    )
    write_delivery_record(
        run_dir,
        DeliveryRecord(
            run_id="story-ready",
            issue_number=42,
            pr_url="https://github.com/acme/widgets/pull/99",
            branch="verdict/issue-42",
            base_branch="main",
            integration_commit=root,
            receipt_digest=receipt_digest,
            events_digest=events_digest,
            delivered_at="2026-12-28T00:00:00Z",
            created=True,
            repository="acme/widgets",
        ),
    )
    raw_ref = "review-raw.json"
    review_digest = _raw(run_dir / raw_ref, head=repair_head)
    diff_digest = "sha256:" + ("e" * 64)
    _write_delivery_evidence(
        run_dir,
        _DeliveryEvidence(
            repository="acme/widgets",
            pr_url="https://github.com/acme/widgets/pull/99",
            head_sha=repair_head,
            reviewer_route="review/model",
            reviewer_family="review",
            review_status="PASS",
            review_digest=review_digest,
            checks=({"name": "lint", "status": "completed", "conclusion": "success"},),
            collected_at="2026-12-28T00:00:00Z",
            ci_polls=1,
            producer_families=("producer",),
            fixer_families=(),
            review_fields={
                "raw_ref": raw_ref,
                "head_at_start": repair_head,
                "head_at_end": repair_head,
                "diff_digest": diff_digest,
                "findings_lost": 0,
                "unresolved_findings": 0,
            },
        ),
    )
    return ledger, run_dir, diff_digest


def test_recompute_ready_accepts_sealed_root_descendant(tmp_path: Path) -> None:
    root, head = "f" * 40, "1" * 40
    ledger, run_dir, diff_digest = _repair_ready_inputs(tmp_path, live_head=head, repair_head=head)
    ready, reason = recompute_ready(
        ledger=ledger,
        run_dir=run_dir,
        repository="acme/widgets",
        live_head=head,
        checks={"state": "green", "head_sha": head},
        coverage_adapter=ReviewCoverageAdapter(root=run_dir),
        recomputed_diff_digest=diff_digest,
    )
    assert ready is True
    assert reason == ""
    assert root != head


def test_recompute_ready_rejects_non_descendant_head(tmp_path: Path) -> None:
    head, unrelated = "1" * 40, "2" * 40
    ledger, run_dir, diff_digest = _repair_ready_inputs(
        tmp_path, live_head=unrelated, repair_head=head
    )
    ready, reason = recompute_ready(
        ledger=ledger,
        run_dir=run_dir,
        repository="acme/widgets",
        live_head=unrelated,
        checks={"state": "green", "head_sha": unrelated},
        coverage_adapter=ReviewCoverageAdapter(root=run_dir),
        recomputed_diff_digest=diff_digest,
    )
    assert ready is False
    assert reason == "head_moved_unrecorded"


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


def test_recompute_ready_excludes_fixer_family_whatever_its_case(tmp_path: Path) -> None:
    head = "1" * 40
    ledger, run_dir, diff_digest = _repair_ready_inputs(tmp_path, live_head=head, repair_head=head)
    ready, reason = recompute_ready(
        ledger=ledger,
        run_dir=run_dir,
        repository="acme/widgets",
        live_head=head,
        checks={"state": "green", "head_sha": head},
        coverage_adapter=ReviewCoverageAdapter(root=run_dir),
        recomputed_diff_digest=diff_digest,
        fixer_families={"gpt"},
        reviewer_family="GPT",
    )
    assert (ready, reason) == (False, "review_not_passed")
