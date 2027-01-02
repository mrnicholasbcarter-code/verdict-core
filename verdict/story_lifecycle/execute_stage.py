"""EXECUTE stage: run the existing DAG against the reserved story run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.credentials_store import resolve_api_key
from verdict.orchestration.contracts import WorkGraph
from verdict.orchestration.deliver_publish import run_command
from verdict.orchestration.eligibility_report import GatewayDiscoveryError, build_selector
from verdict.orchestration.executors import DirectGatewayExecutor
from verdict.orchestration.receipt import completion_verdict, verify_run_receipt
from verdict.orchestration.recovery import FailureIntelligence
from verdict.orchestration.review import OpenCodeReviewer
from verdict.orchestration.run import DEFAULT_GATEWAY, GoldenRunResult, run_golden_path
from verdict.orchestration.runtime import RuntimePolicy
from verdict.story_lifecycle.budget import restore_budget
from verdict.story_lifecycle.checkpoint import CheckpointUnrestorableError, SupervisorState
from verdict.story_lifecycle.controller import (
    PreDispatchError,
    StageContext,
    StagePort,
    StageResult,
)
from verdict.story_lifecycle.handoff import HandoffBook
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import (
    _bound_digest,
    _fresh_approval,
    _load_persisted_graph,
    _reserved_run_dir,
)
from verdict.story_lifecycle.replan import current_generation


def make_execute_port(
    *,
    root: Path,
    home: Path,
    issue: int,
    deps: Mapping[str, Any] | None = None,
    capacity: tuple[str, ...] = (),
) -> StagePort:
    """Build the production EXECUTE port. Tests inject runner and design_checker."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult:
        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            return StageResult(StoryEvent.BLOCK, {"reason": reason}, charge_budget=False)
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"}, charge_budget=False)
        loaded = _load_persisted_graph(run_dir, ctx.story_id)
        if loaded is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "plan_missing"}, charge_budget=False)
        if not isinstance(loaded, WorkGraph):
            return StageResult(
                StoryEvent.BLOCK, {"reason": "plan_identity_mismatch"}, charge_budget=False
            )
        graph = loaded
        try:
            generation = current_generation(run_dir, entries=ctx.ledger.fold())
        except ValueError:
            return StageResult(
                StoryEvent.BLOCK, {"reason": "replan_generation_unverifiable"}, charge_budget=False
            )
        if generation and (
            graph != generation.graph
            or ctx.execution_base != generation.execution_base
            or approval.merge_sha != generation.merge_sha
            or approval.design_digest != generation.design_digest
            or getattr(approval, "content_digest", None) != generation.content_digest
        ):
            return StageResult(
                StoryEvent.BLOCK, {"reason": "plan_identity_mismatch"}, charge_budget=False
            )
        if not ctx.execution_base:
            return StageResult(
                StoryEvent.BLOCK, {"reason": "execution_base_missing"}, charge_budget=False
            )
        book = HandoffBook(
            ctx.lease,
            repository=ctx.identity.repository,
            issue=ctx.issue,
            story_digest=_bound_digest(ctx) or "",
            design_digest=approval.design_digest,
            target_sha=ctx.execution_base,
            root=Path(root),
            run_dir=run_dir,
            clock=ctx.clock,
        )
        completed = _completed_receipt(run_dir, injected)
        # A run that refused its review can leave a receipt that reads complete. It claims
        # BLOCKED, and it stays on disk until the next run seals a new one.
        if completed is not None and completed.get("claimed_outcome") == "COMPLETE":
            if generation and verify_run_receipt(run_dir, repair=False):
                return StageResult(
                    StoryEvent.BLOCK, {"reason": "receipt_mismatch"}, charge_budget=False
                )
            return _completed(ctx, run_dir, graph, completed, book, reused=True)
        if generation:
            head = run_command(["git", "rev-parse", "HEAD"], root)
            if head.returncode != 0 or head.stdout.strip() != generation.execution_base:
                return StageResult(
                    StoryEvent.BLOCK, {"reason": "plan_identity_mismatch"}, charge_budget=False
                )
        try:
            result = _invoke_run(
                ctx,
                root=root,
                home=home,
                run_dir=run_dir,
                graph=graph,
                deps=injected,
                capacity=capacity,
                book=book,
            )
        except CheckpointUnrestorableError:
            return StageResult(StoryEvent.BLOCK, {"reason": "checkpoint_unrestorable"})
        except (RuntimeError, OSError, ValueError) as exc:
            detail = str(exc)
            code = "execute_unavailable" if "unavailable" in detail else "execute_failed"
            if detail in {
                "execute_unavailable",
                "execute_failed",
                "checkpoint_unrestorable",
                "plan_missing",
            }:
                code = detail
            return StageResult(
                StoryEvent.BLOCK,
                {"reason": code},
                charge_budget=not isinstance(exc, PreDispatchError),
            )
        if result.outcome == "CANCELLED":
            return StageResult(StoryEvent.CANCEL, {"reason": result.reason or "cancelled"})
        if result.outcome != "COMPLETE":
            reason = result.reason or "execute_blocked"
            # completion_verdict gives this exact reason only when no node of any kind
            # was dispatched, so nothing was spent on a worker.
            pre_dispatch = reason == "preflight_refused"
            return StageResult(StoryEvent.BLOCK, {"reason": reason}, charge_budget=not pre_dispatch)
        return _completed(
            ctx, result.run_dir, graph, _read_receipt(result.receipt_path), book, reused=False
        )

    return _port


def _has_checkpoint(ctx: StageContext) -> bool:
    return any(entry.kind == "checkpoint" for entry in ctx.ledger.fold())


def _file_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _read_receipt(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _completed_receipt(run_dir: Path, deps: Mapping[str, Any]) -> dict[str, Any] | None:
    receipt = _read_receipt(run_dir / "receipt.json")
    if not receipt:
        return None
    checker = deps.get("completion_checker") or completion_verdict
    outcome, _reason = checker(receipt)
    if outcome != "COMPLETE":
        return None
    return receipt


def _invoke_run(
    ctx: StageContext,
    *,
    root: Path,
    home: Path,
    run_dir: Path,
    graph: WorkGraph,
    deps: Mapping[str, Any],
    book: HandoffBook,
    capacity: tuple[str, ...] = (),
) -> GoldenRunResult:
    restore = _restore_callback(ctx)
    save = _save_callback(ctx)
    runner = deps.get("runner")
    kwargs: dict[str, Any] = {
        "goal": graph.goal,
        "repo": Path(root),
        "runs_root": run_dir.parent,
        "graph": graph,
        "run_id": ctx.story_id,
        "checkpoint_restore": restore,
        "checkpoint_save": save,
        "execution_base": ctx.execution_base,
        "handoffs": book,
    }
    if callable(runner):
        result = runner(**kwargs)
    else:
        result = _live_run(home=home, run_dir=run_dir, capacity=capacity, **kwargs)
    if not isinstance(result, GoldenRunResult):
        raise RuntimeError("execute_failed")
    return result


def _restore_callback(ctx: StageContext) -> Any:
    def _restore(
        nodes: Mapping[str, Any], processed_control_ids: set[str], supervisor: Any
    ) -> dict[str, int]:
        if not _has_checkpoint(ctx):
            return {}
        if ctx.node_checkpoint is None:
            raise CheckpointUnrestorableError()
        return ctx.node_checkpoint.restore(nodes, processed_control_ids, supervisor)

    return _restore


def _save_callback(ctx: StageContext) -> Any:
    def _save(
        nodes: Mapping[str, Any],
        processed_control_ids: set[str],
        supervisor: Any,
        counters: Mapping[str, int],
    ) -> None:
        if ctx.node_checkpoint is None:
            return
        deadline = float(getattr(supervisor, "deadline", 0.0) or 0.0)
        if deadline <= 0:
            deadline = restore_budget(ctx.ledger).deadline
        restarts = int(getattr(supervisor, "restart_count", ctx.supervisor_restarts) or 0)
        ctx.node_checkpoint.save(
            nodes, set(processed_control_ids), SupervisorState(restarts, deadline), dict(counters)
        )

    return _save


def _s06_wrap(executor: Any, *, role: str) -> Any:
    from verdict.orchestration.s06_executor import wrap_from_env

    return wrap_from_env(executor, role=role)


def _live_run(
    *,
    home: Path,
    run_dir: Path,
    goal: str,
    repo: Path,
    runs_root: Path,
    graph: WorkGraph,
    run_id: str,
    checkpoint_restore: Any,
    checkpoint_save: Any,
    execution_base: str | None,
    handoffs: HandoffBook,
    capacity: tuple[str, ...] = (),
) -> GoldenRunResult:
    del home, execution_base
    api_key = resolve_api_key()
    if api_key is None:
        raise PreDispatchError("execute_unavailable")
    gateway = os.environ.get("VERDICT_GATEWAY", DEFAULT_GATEWAY)
    try:
        selector = build_selector(gateway, scope="", prefer="claude", capacity=capacity)
    except GatewayDiscoveryError as exc:
        from verdict.orchestration.s06_faults import FAULT_ENV, record_fault_evidence

        if os.environ.get(FAULT_ENV) == "network_partition" and exc.status_code is None:
            record_fault_evidence(
                {
                    "fault_type": "network_partition",
                    "fault_fired": True,
                    "gateway_attempted": True,
                    "connection_refused": True,
                    "source": "execute",
                    "gateway": gateway,
                    "detail": str(exc)[:240],
                },
                run_dir=run_dir,
            )
        raise PreDispatchError("execute_unavailable") from exc
    reviewer = OpenCodeReviewer(
        selector, out_dir=run_dir / "review", gateway_url=gateway.rstrip("/") + "/v1"
    )
    remaining = RuntimePolicy().run_deadline_seconds
    return asyncio.run(
        run_golden_path(
            goal,
            repo=repo,
            runs_root=runs_root,
            selector=selector,
            executor=_s06_wrap(
                DirectGatewayExecutor(base_url=gateway, api_key=api_key), role="worker"
            ),
            classifier=FailureIntelligence(),
            planner_executor=_s06_wrap(
                DirectGatewayExecutor(base_url=gateway, api_key=api_key), role="planner"
            ),
            reviewer=reviewer,
            graph=graph,
            run_id=run_id,
            policy=RuntimePolicy(
                require_review=True, run_deadline_seconds=remaining, escalation_fallback=False
            ),
            checkpoint_restore=checkpoint_restore,
            checkpoint_save=checkpoint_save,
            handoffs=handoffs,
        )
    )


def _completed(
    ctx: StageContext,
    run_dir: Path,
    graph: WorkGraph,
    receipt: Mapping[str, Any],
    book: HandoffBook,
    *,
    reused: bool,
) -> StageResult:
    events_path = run_dir / "events.jsonl"
    receipt_path = run_dir / "receipt.json"
    receipt_digest = _file_digest(receipt_path) if receipt_path.is_file() else ""
    events_digest = _file_digest(events_path) if events_path.is_file() else ""
    problem = book.finish(graph, {"receipt": receipt_digest, "events": events_digest})
    if problem:
        return StageResult(StoryEvent.BLOCK, {"reason": problem}, charge_budget=not reused)
    already = any(
        entry.kind == "run_completed" and entry.fields.get("status") == "COMPLETE"
        for entry in ctx.ledger.fold()
    )
    if not already:
        ctx.lease.append(
            "run_completed",
            {
                "status": "COMPLETE",
                "run_id": ctx.story_id,
                "graph_digest": graph.digest(),
                "receipt_digest": receipt_digest,
                "events_digest": events_digest,
                "execution_base": ctx.execution_base,
                "content_digest": _bound_digest(ctx),
            },
        )
    return StageResult(
        StoryEvent.RUN_COMPLETED,
        {
            "status": "COMPLETE",
            "run_id": ctx.story_id,
            "graph_digest": graph.digest(),
            "receipt_digest": receipt_digest,
            "events_digest": events_digest,
            "execution_base": ctx.execution_base,
            "reused": reused,
            "receipt_schema": receipt.get("schema", ""),
        },
    )
