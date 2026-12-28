"""DELIVER stage: publish a sealed bound run through the existing delivery service."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver import DeliverPlan, plan_delivery
from verdict.orchestration.deliver_review import DEFAULT_GATEWAY, make_cross_family_reviewer
from verdict.orchestration.deliver_service import (
    DeliverOutcome,
    DeliverRunRequest,
    DeliverStatus,
    deliver_run,
    read_delivery_record,
)
from verdict.orchestration.ready_gate import PrReadyReason
from verdict.story_lifecycle.binding import ReadRunBindingPort
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _bound_digest, _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.repository import repository_state_dir


def make_deliver_port(
    *,
    root: Path,
    home: Path,
    issue: int,
    deps: Mapping[str, Any] | None = None,
    capacity: tuple[str, ...] = (),
) -> StagePort:
    """Build the production DELIVER port. Tests inject a deliverer and design checker."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult:
        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            return StageResult(StoryEvent.BLOCK, {"reason": reason})
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"})
        sealed = next(
            (entry for entry in reversed(ctx.ledger.fold()) if entry.kind == "run_sealed"), None
        )
        if sealed is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_binding_missing"})
        state_home = repository_state_dir(Path(root), home=Path(home))
        reader = (
            injected.get("binding_reader")
            or ReadRunBindingPort(ctx.identity.repository, state_home).read_run_binding
        )
        binding = reader(ctx.story_id)
        if not isinstance(binding, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "run_binding_missing"})
        bound = _bound_digest(ctx)
        if bound and binding.get("content_digest") not in {None, bound}:
            return StageResult(StoryEvent.BLOCK, {"reason": "design_not_approved"})
        gate = EffectGate(ctx.lease, ctx.identity.repository, issue)
        effect = Effect(
            stage="DELIVER",
            kind="deliver_publish",
            target=ctx.story_id,
            ordinal=0,
            identity={
                "run_id": ctx.story_id,
                "issue": issue,
                "content_digest": str(binding.get("content_digest") or bound or ""),
            },
            retry_safety="none",
        )

        def _reconcile(identity: dict[str, Any]) -> dict[str, Any] | None:
            observed = _observed_delivery(run_dir, ctx.story_id, issue)
            if observed is None:
                return None
            return {"identity": identity, "state": "published", **observed}

        request = DeliverRunRequest(
            run_dir=run_dir,
            issue_number=issue,
            repository=ctx.identity.repository,
            repo_root=Path(root),
            content_digest=str(binding.get("content_digest") or bound or ""),
            run_ready_gate=True,
            manual_unbound=False,
        )
        plan: DeliverPlan | None = None
        try:
            decision = plan_delivery(request)
            if isinstance(decision, DeliverPlan):
                plan = decision
        except Exception:
            plan = None
        needs_reviewer = plan is not None and plan.review.level != "family"
        reviewer: Any = None
        if "reviewer" in injected:
            reviewer = injected.get("reviewer")
        elif needs_reviewer:
            try:
                reviewer = make_cross_family_reviewer(
                    repo=Path(root),
                    out_dir=run_dir / "deliver-review",
                    gateway=DEFAULT_GATEWAY,
                    capacity=capacity,
                )
            except Exception:
                reviewer = None
        if needs_reviewer and reviewer is None:
            return StageResult(
                StoryEvent.BLOCK, {"reason": PrReadyReason.NO_CROSS_FAMILY_REVIEWER.value}
            )

        def _dispatch(_identity: dict[str, Any]) -> dict[str, Any]:
            deliverer = injected.get("deliverer") or deliver_run
            if reviewer is not None:
                outcome = deliverer(request, reviewer=reviewer, read_run_binding=reader)
            else:
                outcome = deliverer(request, read_run_binding=reader)
            return _outcome_payload(outcome)

        published = gate.run(effect, _dispatch, _reconcile)
        if published is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "effect_unconfirmed"})
        if not isinstance(published, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "delivery_failed"})
        status = str(published.get("status") or "")
        reason = str(published.get("reason") or "")
        if reason == "cancelled" or status == "cancelled":
            return StageResult(StoryEvent.CANCEL, {"reason": "cancelled"})
        if status not in {
            DeliverStatus.DELIVERED.value,
            DeliverStatus.ADOPTED_READY.value,
            DeliverStatus.ALREADY_DELIVERED.value,
            "published",
        }:
            return StageResult(StoryEvent.BLOCK, {"reason": reason or status or "delivery_failed"})
        ready = published.get("ready") is True
        if not ready:
            return StageResult(
                StoryEvent.BLOCK,
                {"reason": str(published.get("ready_reason") or "ready_gate_failed")},
            )
        pr_url = str(published.get("pr_url") or "")
        if not pr_url:
            observed = _observed_delivery(run_dir, ctx.story_id, issue)
            if observed is None:
                return StageResult(StoryEvent.BLOCK, {"reason": "delivery_failed"})
            published = {**dict(published), **observed}
            pr_url = str(published.get("pr_url") or "")
        if not pr_url:
            return StageResult(StoryEvent.BLOCK, {"reason": "delivery_failed"})
        ready_effect = Effect(
            stage="READY",
            kind="ready_mark",
            target=pr_url,
            ordinal=0,
            identity={"pr_url": pr_url, "head": str(published.get("integration_commit") or "")},
            retry_safety="state-set",
        )

        def _ready_dispatch(_identity: dict[str, Any]) -> dict[str, Any]:
            return {"pr_url": pr_url, "ready": True}

        def _ready_reconcile(identity: dict[str, Any]) -> dict[str, Any] | None:
            observed = _observed_delivery(run_dir, ctx.story_id, issue)
            if observed is None or observed.get("ready") is not True:
                return None
            return {"identity": identity, "state": "ready", **observed}

        marked = gate.run(ready_effect, _ready_dispatch, _ready_reconcile)
        if marked is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "effect_unconfirmed"})
        return StageResult(
            StoryEvent.DELIVERY_PUBLISHED,
            {
                "run_id": ctx.story_id,
                "pr_url": pr_url,
                "branch": str(published.get("branch") or ""),
                "integration_commit": str(
                    published.get("integration_commit")
                    or sealed.fields.get("integration_commit")
                    or ""
                ),
                "content_digest": str(binding.get("content_digest") or bound or ""),
                "ready": True,
            },
        )

    return _port


def _observed_delivery(run_dir: Path, story_id: str, issue: int) -> dict[str, Any] | None:
    try:
        record = read_delivery_record(run_dir)
    except ValueError:
        return None
    if record is None:
        return None
    if record.run_id != story_id or record.issue_number != issue or not record.pr_url:
        return None
    return {
        "status": "published",
        "pr_url": record.pr_url,
        "branch": record.branch,
        "integration_commit": record.integration_commit,
        "run_id": record.run_id,
        "ready": record.ready,
        "ready_reason": record.ready_reason,
    }


def _outcome_payload(outcome: Any) -> dict[str, Any]:
    if isinstance(outcome, DeliverOutcome):
        return {
            "status": outcome.status.value,
            "reason": outcome.reason,
            "pr_url": outcome.pr_url,
            "branch": outcome.branch,
            "integration_commit": outcome.integration_commit,
            "run_id": outcome.run_id,
            "ready": outcome.ready,
            "ready_reason": outcome.ready_reason,
        }
    if isinstance(outcome, Mapping):
        return dict(outcome)
    raise RuntimeError("delivery_failed")
