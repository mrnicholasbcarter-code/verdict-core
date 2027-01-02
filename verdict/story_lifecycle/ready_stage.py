"""READY stage: revalidate exact-head checks without authorizing merge."""

from __future__ import annotations

import hashlib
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
from verdict.story_lifecycle.repair_lineage import (
    lookalike_without_intent,
    walk_ledger_repair_lineage,
    walk_repair_lineage,
)
from verdict.story_lifecycle.review_coverage import (
    ReviewCoverage,
    ReviewCoverageAdapter,
    _is_sha40,
    _parse_supported,
    _read_confined_bounded,
)
from verdict.story_lifecycle.wait_checks_stage import read_checks, read_pr


class _OcrCoverage(ReviewCoverageAdapter):
    """OCR v1 reports the resolved commit under manifest.input, not manifest.head."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.root = root

    def read(
        self,
        raw_ref: str,
        *,
        expected_digest: str,
        expected_head: str,
        trusted_root: Path | str | None = None,
    ) -> ReviewCoverage | None:
        if raw_ref not in {"review/ocr-raw.json", "deliver-review/ocr-raw.json"}:
            return None
        raw = _read_confined_bounded(self.root, raw_ref)
        if not raw or "sha256:" + hashlib.sha256(raw).hexdigest() != expected_digest:
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
            manifest = payload["manifest"]
            inputs = manifest["input"]
            if (
                manifest["schema_version"] != "ocr.run-manifest/v1"
                or manifest["terminal_state"] != "complete"
                or inputs["mode"] != "range"
                or inputs["requested_head"] != expected_head
                or inputs["resolved_head"] != expected_head
            ):
                return None
            payload.setdefault("head", inputs["resolved_head"])
            parsed = _parse_supported(payload)
        except (KeyError, TypeError, ValueError, RecursionError):
            return None
        if parsed is None:
            return None
        selected, completed, head = parsed
        if (
            head != expected_head
            or len(set(selected)) != len(selected)
            or len(selected) != len(completed)
            or set(selected) != set(completed)
        ):
            return None
        return ReviewCoverage(tuple(selected), tuple(completed), head)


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
            if walk_repair_lineage(
                run_dir, delivery_head=delivery_head, target_head=live_head
            ) or walk_ledger_repair_lineage(
                ctx.ledger, delivery_head=delivery_head, target_head=live_head
            ):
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
            if record.ready_evidence_digest or record.review_level:
                return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
            return None
        if record.review_level and not record.ready_evidence_digest:
            return StageResult(StoryEvent.BLOCK, {"reason": "review_coverage_unverified"})
        if record.ready_evidence_digest:
            digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
            if record.ready_evidence_digest != "sha256:" + digest:
                return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if str(evidence.get("head_sha") or "").lower() != live_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        if str(evidence.get("review_status") or "") != "PASS":
            return StageResult(StoryEvent.BLOCK, {"reason": "review_not_passed"})
        if not ready_evidence_matches(
            run_dir, repository=ctx.identity.repository, pr_url=record.pr_url, head_sha=live_head
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        findings_lost = _resolve_count(evidence.get("findings_lost"))
        unresolved_findings = _resolve_count(evidence.get("unresolved_findings"))
        if findings_lost is None or unresolved_findings is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_malformed"})
        producer_families = _resolve_families(evidence.get("producer_families"))
        fixer_families = _resolve_families(evidence.get("fixer_families"))
        ledger_fixer_families = _fixer_families_from_ledger(ctx)
        if producer_families is None or fixer_families is None or ledger_fixer_families is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_malformed"})
        fixer_families.update(ledger_fixer_families)
        repaired = live_head != str(record.integration_commit or "").lower()
        if _repair_family_unresolved(ctx) or (repaired and not fixer_families):
            return StageResult(StoryEvent.BLOCK, {"reason": "no_cross_family_reviewer"})
        raw_ref = evidence.get("raw_ref")
        if not isinstance(raw_ref, str) or not raw_ref:
            return StageResult(StoryEvent.BLOCK, {"reason": "review_coverage_unverified"})
        start, end = evidence.get("head_at_start"), evidence.get("head_at_end")
        if not _is_sha40(start) or not _is_sha40(end) or start != live_head or end != live_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "review_not_passed"})
        adapter = (
            _OcrCoverage(run_dir)
            if record.ready_evidence_digest
            else ReviewCoverageAdapter(root=run_dir)
        )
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
            producer_families=producer_families | set(injected.get("producer_families") or ()),
            fixer_families=fixer_families | set(injected.get("fixer_families") or ()),
            review_raw_ref=raw_ref or None,
            review_digest=str(evidence.get("review_digest") or "") or None,
            review_status=str(evidence.get("review_status") or ""),
            findings_lost=findings_lost,
            unresolved_findings=unresolved_findings,
            head_at_start=start,
            head_at_end=end,
            diff_digest=str(evidence.get("diff_digest") or "") or None,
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


def _resolve_count(value: Any) -> int | None:
    """Accept only an explicitly persisted, valid non-negative integer counter."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _resolve_families(value: Any) -> set[str] | None:
    """Return normalized family names only from an explicit persisted list."""
    if not isinstance(value, list):
        return None
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return None
    return {item.strip().lower() for item in value}


def _fixer_families_from_ledger(ctx: StageContext) -> set[str] | None:
    """Collect fixer families durably recorded by completed CI repair transitions."""
    families: set[str] = set()
    for entry in ctx.ledger.fold():
        if (
            entry.kind != "transition"
            or entry.fields.get("event") != StoryEvent.REPAIR_COMPLETED.value
        ):
            continue
        evidence = entry.fields.get("evidence")
        if not isinstance(evidence, Mapping):
            return None
        family = evidence.get("fixer_family")
        if family is not None:
            if not isinstance(family, str) or not family.strip():
                return None
            families.add(family.strip().lower())
        families.update(_resolve_families(evidence.get("fixer_families")) or ())
    return families


def _repair_family_unresolved(ctx: StageContext) -> bool:
    """True when a completed repair does not name the family of every fixer route."""
    for entry in ctx.ledger.fold():
        if (
            entry.kind != "transition"
            or entry.fields.get("event") != StoryEvent.REPAIR_COMPLETED.value
        ):
            continue
        evidence = entry.fields.get("evidence") or {}
        if evidence.get("fixer_family") is None:
            return True
        if "fixer_families" in evidence and _resolve_families(evidence["fixer_families"]) is None:
            return True
    return False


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
