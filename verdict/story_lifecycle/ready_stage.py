"""READY stage: revalidate exact-head checks without authorizing merge."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_publish import run_command
from verdict.orchestration.deliver_service import (
    read_delivery_record,
    read_ready_evidence,
    ready_evidence_matches,
)
from verdict.orchestration.ready_gate import mark_pr_ready
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.github_surface import RecordingRunner, assert_lifecycle_surface
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.readiness import git_diff_digest, recompute_ready
from verdict.story_lifecycle.repair_lineage import lookalike_without_intent, walk_repair_lineage
from verdict.story_lifecycle.review_coverage import ReviewCoverageAdapter, _is_sha40
from verdict.story_lifecycle.wait_checks_stage import read_checks, read_pr


def make_ready_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Hold READY until independent review evidence exists. Never merge."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult | None:
        inner = injected.get("runner") or run_command
        recorder = RecordingRunner(inner)

        def runner(argv: Any, cwd: Any = None, **kwargs: Any) -> Any:
            return recorder(argv, cwd, **kwargs)

        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            mapped = "design_changed" if reason == "design_changed" else reason
            return StageResult(StoryEvent.BLOCK, {"reason": mapped})
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"})
        try:
            record = read_delivery_record(run_dir)
        except ValueError:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if record is None or record.run_id != ctx.story_id or not record.pr_url:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if not _is_sha40(record.integration_commit):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        expected_head = record.integration_commit.lower()
        observe = dict(injected)
        observe["runner"] = runner
        snapshot = read_pr(record.pr_url, ctx=ctx, root=root, deps=observe)
        try:
            assert_lifecycle_surface(recorder.commands)
        except ValueError:
            return StageResult(StoryEvent.BLOCK, {"reason": "github_surface_violation"})
        if snapshot is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        state = str(snapshot.get("state") or "").upper()
        if state == "CLOSED":
            return StageResult(StoryEvent.BLOCK, {"reason": "pr_closed_unmerged"})
        if state == "MERGED":
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_observed_early"})
        if not _is_sha40(snapshot.get("head_sha")):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        live_head = str(snapshot["head_sha"]).lower()
        delivery_head = expected_head
        if live_head != expected_head:
            if walk_repair_lineage(run_dir, delivery_head=delivery_head, target_head=live_head):
                expected_head = live_head
            elif lookalike_without_intent(
                run_dir, delivery_head=delivery_head, target_head=live_head
            ):
                reason_code = (
                    "repair_chain_unverified"
                    if (run_dir / "ci_repair.json").is_file()
                    else "head_moved"
                )
                return StageResult(StoryEvent.BLOCK, {"reason": reason_code})
            else:
                return StageResult(StoryEvent.BLOCK, {"reason": "head_moved_unrecorded"})
        observed = read_checks(live_head, ctx=ctx, root=root, deps=observe)
        if not isinstance(observed, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        if str(observed.get("head_sha") or "").lower() != live_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        check_state = str(observed.get("state") or "")
        if check_state == "pending":
            return None
        if check_state != "green":
            if snapshot.get("is_draft") is False:
                return StageResult(StoryEvent.BLOCK, {"reason": "checks_not_green"})
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_not_green"})
        readiness = injected.get("readiness_checker")
        if callable(readiness):
            verdict = readiness(record, observed)
            if isinstance(verdict, Mapping) and verdict.get("ready") is True:
                marked = _mark_ready(ctx, record, live_head, injected, runner)
                if marked is not None:
                    return marked
                return _merge_wait(ctx, record, live_head)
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
            return None
        raw_evidence = _raw_evidence(run_dir)
        if str(evidence.get("head_sha") or "").lower() != live_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        if str(evidence.get("review_status") or "") != "PASS":
            return StageResult(StoryEvent.BLOCK, {"reason": "review_not_passed"})
        if not ready_evidence_matches(
            run_dir, repository=ctx.identity.repository, pr_url=record.pr_url, head_sha=live_head
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        findings_lost = _resolve_count(
            injected.get("findings_lost"), raw_evidence.get("findings_lost")
        )
        unresolved_findings = _resolve_count(
            injected.get("unresolved_findings"), raw_evidence.get("unresolved_findings")
        )
        if findings_lost is None or unresolved_findings is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_malformed"})
        injected_adapter = injected.get("coverage_adapter")
        adapter = (
            injected_adapter
            if isinstance(injected_adapter, ReviewCoverageAdapter)
            else ReviewCoverageAdapter(root=run_dir)
        )
        raw_ref = str(injected.get("review_raw_ref") or raw_evidence.get("raw_ref") or "")
        if not raw_ref:
            candidate = run_dir / "review-raw.json"
            if candidate.is_file() and not candidate.is_symlink():
                raw_ref = str(candidate)
        base = str(record.base_branch or "main")
        diff_reader = injected.get("diff_digest_reader")
        if callable(diff_reader):
            recomputed = diff_reader(base, live_head)
        else:
            recomputed = git_diff_digest(Path(root), base, live_head, runner=runner)
        ready, block_reason = recompute_ready(
            ledger=ctx.ledger,
            run_dir=run_dir,
            repository=ctx.identity.repository,
            live_head=live_head,
            checks=observed,
            coverage_adapter=adapter,
            producer_families=set(injected.get("producer_families") or ()),
            fixer_families=set(injected.get("fixer_families") or ()),
            review_raw_ref=raw_ref or None,
            review_digest=str(evidence.get("review_digest") or "") or None,
            review_status=str(evidence.get("review_status") or ""),
            findings_lost=findings_lost,
            unresolved_findings=unresolved_findings,
            head_at_start=str(raw_evidence.get("head_at_start") or evidence.get("head_sha") or ""),
            head_at_end=str(raw_evidence.get("head_at_end") or evidence.get("head_sha") or ""),
            diff_digest=str(raw_evidence.get("diff_digest") or "") or None,
            recomputed_diff_digest=str(recomputed or "") or None,
            reviewer_family=str(evidence.get("reviewer_family") or ""),
        )
        try:
            assert_lifecycle_surface(recorder.commands)
        except ValueError:
            return StageResult(StoryEvent.BLOCK, {"reason": "github_surface_violation"})
        if not ready:
            if block_reason == "evidence_missing":
                return None
            return StageResult(StoryEvent.BLOCK, {"reason": block_reason})
        marked = _mark_ready(ctx, record, live_head, injected, runner)
        if marked is not None:
            return marked
        ctx.lease.append(
            "ready_evidence",
            {
                "head": live_head,
                "pr_url": record.pr_url,
                "receipt_digest": record.receipt_digest,
                "events_digest": record.events_digest,
            },
        )
        return _merge_wait(ctx, record, live_head)

    return _port


def _resolve_count(*values: Any) -> int | None:
    """Validate every present count; return the first nonzero valid int or 0."""
    selected = 0
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        if selected == 0 and value:
            selected = value
    return selected


def _raw_evidence(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "delivery-ready-evidence.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _mark_ready(
    ctx: StageContext, record: Any, head: str, injected: Mapping[str, Any], runner: Any
) -> StageResult | None:
    gate = EffectGate(ctx.lease, ctx.identity.repository, ctx.issue)
    effect = Effect(
        stage="READY",
        kind="ready_mark",
        target=str(record.pr_url),
        ordinal=0,
        identity={"pr_url": record.pr_url, "head": head},
        retry_safety="state-set",
    )

    def dispatch(_identity: dict[str, Any]) -> dict[str, Any]:
        marker = injected.get("ready_marker")
        if callable(marker):
            outcome = marker(record.pr_url, head)
            ready = outcome is True or (
                isinstance(outcome, Mapping) and outcome.get("ready") is True
            )
            return {"pr_url": record.pr_url, "ready": ready, "head": head}
        result = mark_pr_ready(
            pr_ref=str(record.pr_url),
            repository=ctx.identity.repository,
            runner=runner,
            cwd=Path(ctx.repository),
        )
        return {
            "pr_url": record.pr_url,
            "ready": bool(getattr(result, "ready", False) or getattr(result, "ok", False)),
            "head": head,
        }

    def reconcile(identity: dict[str, Any]) -> dict[str, Any] | None:
        reader = injected.get("pr_reader")
        snapshot = reader(record.pr_url) if callable(reader) else None
        if isinstance(snapshot, Mapping) and snapshot.get("is_draft") is False:
            return {"identity": identity, "state": "ready", "pr_url": record.pr_url}
        return None

    marked = gate.run(effect, dispatch, reconcile)
    if marked is None:
        return StageResult(StoryEvent.BLOCK, {"reason": "effect_unconfirmed"})
    if isinstance(marked, Mapping) and marked.get("ready") is False:
        return StageResult(StoryEvent.BLOCK, {"reason": "ready_mark_failed"})
    return None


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
