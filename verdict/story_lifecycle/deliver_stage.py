"""DELIVER stage: publish a sealed bound run through the existing delivery service."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver import (
    DEFAULT_BASE_BRANCH,
    DeliverPlan,
    head_branch_name,
    plan_delivery,
)
from verdict.orchestration.deliver_guard import delivery_is_quiet
from verdict.orchestration.deliver_review import DEFAULT_GATEWAY, make_cross_family_reviewer
from verdict.orchestration.deliver_service import (
    DELIVERY_FILE,
    DeliverOutcome,
    DeliverRunRequest,
    DeliverStatus,
    DeliveryRecord,
    deliver_run,
    delivery_shown_live,
    read_delivery_record,
)
from verdict.orchestration.ready_gate import PrReadyReason
from verdict.story_lifecycle.binding import ReadRunBindingPort
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.effects import (
    EFFECT_RETRY_SAFETY,
    Effect,
    EffectGate,
    NotPublishedError,
)
from verdict.story_lifecycle.machine import StoryEvent, is_pr_of
from verdict.story_lifecycle.plan_stage import _bound_digest, _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.repository import repository_state_dir

DELIVER_RETRY_SAFETY = EFFECT_RETRY_SAFETY["deliver_publish"]
# Delivery returns these only before it pushes or creates anything.
_REFUSED_BEFORE_PUBLISH = {"delivery_in_progress", "delivery_protection_unavailable"}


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
        sealed_run = (
            str(sealed.fields.get("integration_commit") or ""),
            str(sealed.fields.get("receipt_digest") or ""),
            str(sealed.fields.get("events_digest") or ""),
        )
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
            retry_safety=DELIVER_RETRY_SAFETY,
        )
        # Only an intent recorded under this rule pushed with the protection that proves it.
        earlier = [
            entry
            for entry in ctx.ledger.fold()
            if entry.kind == "intent" and entry.fields.get("effect_id") == gate.effect_id(effect)
        ]
        retry_proof = (
            bool(earlier)
            and all(e.fields.get("retry_safety") == "local-proven-by-death" for e in earlier)
            # A record that cannot be adopted is left for a person, not published over.
            and not (run_dir / DELIVERY_FILE).exists()
            and delivery_is_quiet(Path(root), ctx.story_id)
        )

        def _reconcile(identity: dict[str, Any]) -> dict[str, Any] | None:
            # The record may predate the interrupted publish, so adopt only one GitHub shows.
            try:
                record = (injected.get("live_check") or delivery_shown_live)(request)
            except Exception:
                record = None
            observed = _sealed_delivery(record, ctx, issue, sealed_run)
            if observed is None:
                return None
            return {"identity": identity, "state": "published", **observed}

        request = DeliverRunRequest(
            run_dir=run_dir,
            issue_number=issue,
            repository=ctx.identity.repository,
            repo_root=Path(root),
            content_digest=str(binding.get("content_digest") or bound or ""),
            sealed_run=sealed_run,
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
            payload = _outcome_payload(outcome)
            if payload.get("reason") in _REFUSED_BEFORE_PUBLISH:
                raise NotPublishedError(payload)
            return payload

        published = gate.run(effect, _dispatch, _reconcile, retry_proof=retry_proof)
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
        # A red draft can reach CI repair only when the sealed record agrees.
        observed = _observed_delivery(run_dir, ctx, issue, sealed_run)
        red = PrReadyReason.CI_RED.value
        for_repair = (
            published.get("ready_reason") == red
            and observed is not None
            and observed["ready_reason"] == red
            and observed["ready"] is False
        )
        if published.get("ready") is not True and not for_repair:
            return StageResult(
                StoryEvent.BLOCK,
                {"reason": str(published.get("ready_reason") or "ready_gate_failed")},
            )
        # The gate replays a completed publish without dispatching, so check the record here too.
        if observed is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "delivery_failed"})
        pr_url = str(observed["pr_url"])
        if any(published.get(k) not in {None, "", observed[k]} for k in ("pr_url", "branch")):
            return StageResult(StoryEvent.BLOCK, {"reason": "delivery_failed"})
        if observed["ready"] is not True and not for_repair:
            return StageResult(StoryEvent.BLOCK, {"reason": "delivery_failed"})
        return StageResult(
            StoryEvent.DELIVERY_PUBLISHED,
            {
                "run_id": ctx.story_id,
                "pr_url": pr_url,
                "branch": str(observed["branch"] or ""),
                "integration_commit": sealed_run[0],
                "content_digest": str(binding.get("content_digest") or bound or ""),
                "ready": True,
            },
        )

    return _port


def _observed_delivery(
    run_dir: Path, ctx: StageContext, issue: int, sealed_run: tuple[str, str, str]
) -> dict[str, Any] | None:
    try:
        record = read_delivery_record(run_dir)
    except ValueError:
        return None
    return _sealed_delivery(record, ctx, issue, sealed_run)


def _sealed_delivery(
    record: DeliveryRecord | None, ctx: StageContext, issue: int, sealed_run: tuple[str, str, str]
) -> dict[str, Any] | None:
    if record is None:
        return None
    if record.run_id != ctx.story_id or record.issue_number != issue or not record.pr_url:
        return None
    if (record.integration_commit, record.receipt_digest, record.events_digest) != sealed_run:
        return None
    # READY and WAIT_MERGE take the base from this record, so it must be the one asked for.
    if record.base_branch != DEFAULT_BASE_BRANCH:
        return None
    if record.branch != head_branch_name(issue):
        return None
    if not is_pr_of(record.pr_url, ctx.identity.repository):
        return None
    if record.repository and record.repository.casefold() != ctx.identity.repository.casefold():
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
