"""READY stage: revalidate exact-head checks without authorizing merge."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_service import read_delivery_record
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
        # Green checks are not merge authorization and are not independent review.
        return None

    return _port
