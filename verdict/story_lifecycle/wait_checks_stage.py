"""WAIT_CHECKS stage: bind required checks to the exact delivered pull-request head."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_publish import read_pr_snapshot, run_command
from verdict.orchestration.deliver_service import read_delivery_record
from verdict.orchestration.ready_gate import _poll_checks_detail
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir


def make_wait_checks_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Build the production WAIT_CHECKS port. Tests inject PR and check readers."""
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
        snapshot = _read_pr(record.pr_url, ctx=ctx, root=root, deps=injected)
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
        observed = _read_checks(live_head, ctx=ctx, root=root, deps=injected)
        if not isinstance(observed, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        check_head = str(observed.get("head_sha") or "").lower()
        if check_head != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        check_state = str(observed.get("state") or "")
        if check_state == "pending":
            return None
        evidence = {
            "repository": ctx.identity.repository,
            "pr_url": record.pr_url,
            "head": expected_head,
            "checks": list(observed.get("checks") or []),
            "merge_authorized": False,
        }
        if check_state == "red":
            return StageResult(StoryEvent.CHECKS_FAILED, evidence)
        if check_state == "green":
            return StageResult(StoryEvent.CHECKS_GREEN, evidence)
        return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})

    return _port


def _read_pr(
    pr_url: str, *, ctx: StageContext, root: Path, deps: Mapping[str, Any]
) -> dict[str, Any] | None:
    reader = deps.get("pr_reader")
    if callable(reader):
        observed = reader(pr_url)
        return dict(observed) if isinstance(observed, Mapping) else None
    snapshot = read_pr_snapshot(
        run_command, pr_url, repository=ctx.identity.repository, cwd=Path(root)
    )
    if snapshot is None:
        return None
    return {
        "state": snapshot.state,
        "head_sha": snapshot.head_sha,
        "url": snapshot.url,
        "is_draft": snapshot.is_draft,
    }


def _read_checks(
    head: str, *, ctx: StageContext, root: Path, deps: Mapping[str, Any]
) -> dict[str, Any] | None:
    reader = deps.get("check_reader")
    if callable(reader):
        observed = reader(head)
        return dict(observed) if isinstance(observed, Mapping) else None
    state, failure, details = _poll_checks_detail(
        run_command, head, Path(root), ctx.identity.repository
    )
    if failure is not None and state != "red":
        return None
    return {"state": state, "head_sha": head, "checks": [dict(item) for item in details]}
