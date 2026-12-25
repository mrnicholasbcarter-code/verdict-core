"""CI_REPAIR stage: observe the red exact head and refuse unauthorized mutations."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_service import read_delivery_record
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.wait_checks_stage import read_checks, read_pr


def make_ci_repair_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Revalidate the red head and stop. Live repair mutations stay disabled."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult:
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
        live_head = str(snapshot.get("head_sha") or "").lower()
        if live_head != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "head_moved"})
        observed = read_checks(live_head, ctx=ctx, root=root, deps=injected)
        if not isinstance(observed, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        if str(observed.get("head_sha") or "").lower() != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        # #1272 owns repair mutations. Until that loop is admitted, stop truthfully.
        return StageResult(StoryEvent.BLOCK, {"reason": "repair_mutations_disabled"})

    return _port
