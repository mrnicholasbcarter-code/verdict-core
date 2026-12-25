"""READY stage: revalidate exact-head checks without authorizing merge."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_service import (
    read_delivery_record,
    read_ready_evidence,
    ready_evidence_matches,
)
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.wait_checks_stage import read_checks, read_pr


def make_ready_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Hold READY until independent review evidence exists. Never merge or mark ready."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult | None:
        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            return StageResult(StoryEvent.BLOCK, {"reason": reason})
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"})
        try:
            record = read_delivery_record(run_dir)
        except ValueError:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if record is None or record.run_id != ctx.story_id or not record.pr_url:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        expected_head = (record.integration_commit or "").lower()
        if len(expected_head) != 40:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        snapshot = read_pr(record.pr_url, ctx=ctx, root=root, deps=injected)
        if snapshot is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        state = str(snapshot.get("state") or "").upper()
        if state == "CLOSED":
            return StageResult(StoryEvent.BLOCK, {"reason": "pr_closed_unmerged"})
        if state == "MERGED":
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_observed_early"})
        live_head = str(snapshot.get("head_sha") or "").lower()
        if live_head != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "head_moved"})
        observed = read_checks(live_head, ctx=ctx, root=root, deps=injected)
        if not isinstance(observed, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        if str(observed.get("head_sha") or "").lower() != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        check_state = str(observed.get("state") or "")
        if check_state == "pending":
            return None
        if check_state != "green":
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_not_green"})
        readiness = injected.get("readiness_checker")
        if callable(readiness):
            verdict = readiness(record, observed)
            if isinstance(verdict, Mapping) and verdict.get("ready") is True:
                return _merge_wait(ctx, record, expected_head)
            return None
        sealed = next(
            (entry for entry in reversed(ctx.ledger.fold()) if entry.kind == "run_sealed"), None
        )
        if sealed is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if (
            record.integration_commit.lower()
            != str(sealed.fields.get("integration_commit") or "").lower()
            or record.receipt_digest != str(sealed.fields.get("receipt_digest") or "")
            or record.events_digest != str(sealed.fields.get("events_digest") or "")
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "receipt_mismatch"})
        try:
            evidence = read_ready_evidence(run_dir)
        except ValueError:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if evidence is None:
            # Green checks are not independent review and are not merge authorization.
            return None
        if str(evidence.get("head_sha") or "").lower() != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        if str(evidence.get("review_status") or "") != "PASS":
            return StageResult(StoryEvent.BLOCK, {"reason": "review_not_passed"})
        if not ready_evidence_matches(
            run_dir,
            repository=ctx.identity.repository,
            pr_url=record.pr_url,
            head_sha=expected_head,
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        return _merge_wait(ctx, record, expected_head)

    return _port


def _merge_wait(ctx: StageContext, record: Any, expected_head: str) -> StageResult:
    return StageResult(
        StoryEvent.MERGE_WAIT_STARTED,
        {
            "repository": ctx.identity.repository,
            "base_branch": record.base_branch or "main",
            "head": expected_head,
            "consumed_head": expected_head,
            "pr_url": record.pr_url,
            "merge_authorized": False,
        },
    )
