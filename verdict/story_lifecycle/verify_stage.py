"""VERIFY stage: bind receipt integrity to the reserved story run and seal it."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import OrchestrationError
from verdict.orchestration.deliver import integration_commit
from verdict.orchestration.receipt import (
    _parse_events_bytes,
    _read_bytes_nofollow,
    completion_verdict,
    verify_run_receipt_from_bytes,
)
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _bound_digest, _fresh_approval, _reserved_run_dir

_LOG = logging.getLogger(__name__)


def make_verify_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Build the production VERIFY port. Tests inject receipt and design checkers."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult:
        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            return StageResult(StoryEvent.BLOCK, {"reason": reason})
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"})
        receipt_path = run_dir / "receipt.json"
        events_path = run_dir / "events.jsonl"
        # Read each file once: every check below, and the commit, describe these bytes.
        try:
            receipt_raw = _read_bytes_nofollow(receipt_path)
            events_raw = _read_bytes_nofollow(events_path)
        except (OrchestrationError, OSError):
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        receipt = _parse_receipt(receipt_raw)
        if not receipt:
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        verifier = injected.get("receipt_verifier") or verify_run_receipt_from_bytes
        try:
            problems = verifier(receipt_raw, events_raw, run_dir)
        except Exception as exc:
            # Rebuilding the receipt reads every payload in the log, and replan files from disk.
            # Evidence it cannot even read is not verified; a crash here would only be retried.
            _LOG.warning("receipt check of %s raised %s", ctx.story_id, type(exc).__name__)
            return StageResult(StoryEvent.BLOCK, {"reason": "receipt_unverifiable"})
        if problems:
            return StageResult(StoryEvent.BLOCK, {"reason": "receipt_mismatch"})
        checker = injected.get("completion_checker") or completion_verdict
        outcome, _detail = checker(receipt)
        if outcome != "COMPLETE":
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        run_id = str(receipt.get("run_id") or "")
        if run_id and run_id != ctx.story_id:
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        receipt_digest = _digest(receipt_raw)
        events_digest = _digest(events_raw)
        completed = next(
            (
                entry
                for entry in reversed(ctx.ledger.fold())
                if entry.kind == "run_completed" and entry.fields.get("status") == "COMPLETE"
            ),
            None,
        )
        if completed is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        if completed.fields.get("run_id") not in {None, ctx.story_id}:
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        if completed.fields.get("receipt_digest") not in {None, receipt_digest}:
            return StageResult(StoryEvent.BLOCK, {"reason": "receipt_mismatch"})
        if completed.fields.get("events_digest") not in {None, events_digest}:
            return StageResult(StoryEvent.BLOCK, {"reason": "receipt_mismatch"})
        bound = _bound_digest(ctx)
        recorded = completed.fields.get("content_digest")
        if bound and recorded not in {None, bound}:
            return StageResult(StoryEvent.BLOCK, {"reason": "design_not_approved"})
        # The receipt binds events.jsonl by digest, so read the commit where DELIVER reads it.
        try:
            commit = integration_commit(_parse_events_bytes(events_raw, events_path))
        except (OrchestrationError, ValueError):
            commit = ""
        if not commit:
            return StageResult(StoryEvent.BLOCK, {"reason": "verification_incomplete"})
        sealed = next(
            (entry for entry in reversed(ctx.ledger.fold()) if entry.kind == "run_sealed"), None
        )
        if sealed is None:
            ctx.lease.append(
                "run_sealed",
                {
                    "integration_commit": commit,
                    "receipt_digest": receipt_digest,
                    "events_digest": events_digest,
                },
            )
        elif (
            sealed.fields.get("integration_commit") != commit
            or sealed.fields.get("receipt_digest") != receipt_digest
            or sealed.fields.get("events_digest") != events_digest
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "receipt_mismatch"})
        return StageResult(
            StoryEvent.VERIFICATION_PASSED,
            {
                "status": "COMPLETE",
                "run_id": ctx.story_id,
                "integration_commit": commit,
                "receipt_digest": receipt_digest,
                "events_digest": events_digest,
                "content_digest": bound,
                "design_digest": str(getattr(approval, "design_digest", "") or ""),
            },
        )

    return _port


def _parse_receipt(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()
