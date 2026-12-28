"""WAIT_CHECKS stage: bind required checks to the exact delivered pull-request head."""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_publish import read_pr_snapshot, run_command
from verdict.orchestration.deliver_service import read_delivery_record
from verdict.orchestration.ready_gate import (
    DEFAULT_CI_DEADLINE_S,
    _poll_checks_detail,
    _read_check_runs,
)
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.repair_lineage import repair_head_from_ledger, walk_repair_lineage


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
        delivery_head = (record.integration_commit or "").lower()
        if len(delivery_head) != 40:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        expected_head = repair_head_from_ledger(ctx.ledger, delivery_head=delivery_head)
        if expected_head is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "repair_chain_unverified"})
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
            if walk_repair_lineage(run_dir, delivery_head=delivery_head, target_head=live_head):
                expected_head = live_head
            else:
                return StageResult(StoryEvent.BLOCK, {"reason": "head_moved"})
        observed = read_checks(live_head, ctx=ctx, root=root, deps=injected)
        if not isinstance(observed, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        from verdict.orchestration.s06_faults import ci_gate_fails, record_fault_evidence

        if ci_gate_fails() and str(observed.get("state") or "") == "red":
            record_fault_evidence(
                {
                    "fault_type": "ci_failure",
                    "fault_fired": True,
                    "ci_gate_failed": True,
                    "source": "wait_checks",
                    "head": live_head,
                    "checks": list(observed.get("checks") or []),
                },
                run_dir=run_dir,
            )
        check_head = str(observed.get("head_sha") or "").lower()
        if check_head != live_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        check_state = str(observed.get("state") or "")
        if check_state == "pending":
            if _checks_timed_out(record.delivered_at, injected):
                return StageResult(StoryEvent.BLOCK, {"reason": "checks_timeout"})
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


def read_pr(
    pr_url: str, *, ctx: StageContext, root: Path, deps: Mapping[str, Any]
) -> dict[str, Any] | None:
    reader = deps.get("pr_reader")
    if callable(reader):
        observed = reader(pr_url)
        return dict(observed) if isinstance(observed, Mapping) else None
    runner = deps.get("runner", run_command)
    if not callable(runner):
        return None
    snapshot = read_pr_snapshot(runner, pr_url, repository=ctx.identity.repository, cwd=Path(root))
    if snapshot is None:
        return None
    return {
        "state": snapshot.state,
        "head_sha": snapshot.head_sha,
        "url": snapshot.url,
        "is_draft": snapshot.is_draft,
    }


def read_checks(
    head: str, *, ctx: StageContext, root: Path, deps: Mapping[str, Any]
) -> dict[str, Any] | None:
    from verdict.orchestration.s06_faults import ci_gate_fails

    if ci_gate_fails():
        return {
            "state": "red",
            "head_sha": head,
            "checks": [{"name": "s06-ci-failure", "state": "red"}],
        }
    reader = deps.get("check_reader")
    if callable(reader):
        observed = reader(head)
        return dict(observed) if isinstance(observed, Mapping) else None
    state, failure, details = _poll_checks_detail(
        run_command, head, Path(root), ctx.identity.repository
    )
    if failure is not None and state != "red":
        return None
    checks = [dict(item) for item in details]
    if state == "red" and not checks:
        checks = _failing_check_details(head, ctx=ctx, root=root)
    return {"state": state, "head_sha": head, "checks": checks}


def _failing_check_details(head: str, *, ctx: StageContext, root: Path) -> list[dict[str, str]]:
    runs, _complete, failure = _read_check_runs(
        run_command, head, Path(root), ctx.identity.repository
    )
    if failure is not None:
        return []
    details: list[dict[str, str]] = []
    for item in runs:
        if not isinstance(item, Mapping):
            continue
        conclusion = str(item.get("conclusion") or "")
        status = str(item.get("status") or "")
        if status == "completed" and conclusion not in {"success", "neutral", "skipped"}:
            details.append(
                {"name": str(item.get("name") or ""), "status": status, "conclusion": conclusion}
            )
    return details


def _checks_timed_out(delivered_at: str, deps: Mapping[str, Any]) -> bool:
    started = _parse_stamp(delivered_at)
    if started is None:
        return False
    clock = deps.get("clock") or time.time
    now = float(clock())
    deadline = deps.get("ci_deadline_s", DEFAULT_CI_DEADLINE_S)
    try:
        limit = float(deadline)
    except (TypeError, ValueError):
        limit = DEFAULT_CI_DEADLINE_S
    return now >= started + limit


def _parse_stamp(value: str) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()
