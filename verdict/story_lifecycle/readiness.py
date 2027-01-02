"""Recompute READY from sealed receipt, repair lineage, checks and review coverage."""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.repair_lineage import walk_ledger_repair_lineage, walk_repair_lineage
from verdict.story_lifecycle.review_coverage import ReviewCoverageAdapter, _is_sha40

DiffRunner = Callable[..., Any]


def git_diff_digest(
    repo: Path, base: str, head: str, *, runner: DiffRunner | None = None
) -> str | None:
    """SHA-256 of ``git diff base...head``. ``None`` when the diff cannot be read."""
    if not base or not head:
        return None
    argv = ["git", "diff", "--no-color", "--no-ext-diff", f"{base}...{head}"]
    try:
        if runner is None:
            completed = subprocess.run(argv, cwd=repo, check=False, capture_output=True, text=True)
        else:
            completed = runner(argv, cwd=repo)
    except (OSError, subprocess.SubprocessError):
        return None
    code = getattr(completed, "returncode", 1)
    if code != 0:
        return None
    stdout = getattr(completed, "stdout", "")
    payload = stdout.encode("utf-8") if isinstance(stdout, str) else bytes(stdout or b"")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def recompute_ready(
    *,
    ledger: StageLedger,
    run_dir: Path,
    repository: str,
    live_head: str,
    checks: Mapping[str, Any] | None,
    coverage_adapter: ReviewCoverageAdapter | None = None,
    producer_families: set[str] | None = None,
    fixer_families: set[str] | None = None,
    review_raw_ref: str | None = None,
    review_digest: str | None = None,
    review_status: str | None = None,
    findings_lost: int = 0,
    unresolved_findings: int = 0,
    head_at_start: str | None = None,
    head_at_end: str | None = None,
    diff_digest: str | None = None,
    recomputed_diff_digest: str | None = None,
    reviewer_family: str | None = None,
) -> tuple[bool, str]:
    """Return (ready, reason). Identity records alone never authorize READY."""
    from verdict.orchestration.deliver_service import read_delivery_record, read_ready_evidence

    sealed = next((entry for entry in reversed(ledger.fold()) if entry.kind == "run_sealed"), None)
    if sealed is None:
        return False, "evidence_missing"
    try:
        record = read_delivery_record(run_dir)
    except ValueError:
        return False, "evidence_missing"
    if record is None or not record.pr_url:
        return False, "evidence_missing"
    if record.repository and repository and record.repository != repository:
        return False, "repository_mismatch"
    if (
        str(record.receipt_digest) != str(sealed.fields.get("receipt_digest") or "")
        or str(record.events_digest) != str(sealed.fields.get("events_digest") or "")
        or str(record.integration_commit or "").lower()
        != str(sealed.fields.get("integration_commit") or "").lower()
    ):
        return False, "receipt_mismatch"
    delivery_head = str(record.integration_commit or "").lower()
    if not _is_sha40(live_head):
        return False, "evidence_missing"
    head = live_head.lower()
    if head != delivery_head:
        lineage = walk_repair_lineage(run_dir, delivery_head=delivery_head, target_head=head)
        if lineage is None:
            lineage = walk_ledger_repair_lineage(
                ledger, delivery_head=delivery_head, target_head=head
            )
        if lineage is None:
            return False, "head_moved_unrecorded"
    if not isinstance(checks, Mapping) or str(checks.get("state") or "") != "green":
        return False, "checks_not_green"
    if str(checks.get("head_sha") or "").lower() != head:
        return False, "checks_stale"
    try:
        evidence = read_ready_evidence(run_dir)
    except ValueError:
        return False, "evidence_missing"
    if evidence is None:
        return False, "evidence_missing"
    status = str(review_status or evidence.get("review_status") or "")
    if status != "PASS" or findings_lost or unresolved_findings:
        return False, "review_not_passed"
    start = (
        head_at_start or evidence.get("head_at_start") or evidence.get("head_sha") or ""
    ).lower()
    end = (head_at_end or evidence.get("head_at_end") or evidence.get("head_sha") or "").lower()
    if start != head or end != head:
        return False, "review_not_passed"
    recorded_diff = str(diff_digest or evidence.get("diff_digest") or "")
    live_diff = str(recomputed_diff_digest or "")
    if not recorded_diff or not live_diff or recorded_diff != live_diff:
        return False, "review_not_passed"
    family = str(reviewer_family or evidence.get("reviewer_family") or "").strip()
    if not family:
        return False, "review_not_passed"
    blocked_families = set(producer_families or ()) | set(fixer_families or ())
    if family.lower() in {item.strip().lower() for item in blocked_families}:
        return False, "review_not_passed"
    adapter = coverage_adapter or ReviewCoverageAdapter(root=run_dir)
    raw_ref = review_raw_ref or str(evidence.get("raw_ref") or "")
    digest = review_digest or str(evidence.get("review_digest") or "")
    coverage = (
        adapter.read(raw_ref, expected_digest=digest, expected_head=head) if raw_ref else None
    )
    if coverage is None:
        return False, "review_coverage_unverified"
    return True, ""
