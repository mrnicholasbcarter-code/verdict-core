"""PLAN stage: reverify the approved design and persist one planner graph."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from verdict.credentials_store import resolve_api_key
from verdict.orchestration.contracts import OrchestrationError, WorkGraph
from verdict.orchestration.eligibility_report import GatewayDiscoveryError, build_selector
from verdict.orchestration.executors import DirectGatewayExecutor
from verdict.orchestration.receipt import EventLog
from verdict.orchestration.recovery import FailureIntelligence
from verdict.orchestration.run import DEFAULT_GATEWAY, plan_with_failover
from verdict.orchestration.spec_draft import (
    _change_id_for,
    _extract_draft_input,
    _load_verified_intake,
    _require_approved_design,
)
from verdict.story_lifecycle.controller import (
    PreDispatchError,
    StageContext,
    StagePort,
    StageResult,
)
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.repository import checked_state_path, write_state_file

_GRAPH_FILE = "graph.json"


def make_plan_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Build the production PLAN port. Tests inject planner and design_checker."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult:
        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            return StageResult(StoryEvent.BLOCK, {"reason": reason}, charge_budget=False)
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"}, charge_budget=False)
        existing = _load_persisted_graph(run_dir, ctx.story_id)
        if isinstance(existing, WorkGraph):
            return _planned(ctx, approval, existing, reused=True)
        if existing is False:
            return StageResult(
                StoryEvent.BLOCK, {"reason": "plan_identity_mismatch"}, charge_budget=False
            )
        try:
            graph = _invoke_planner(ctx, root=root, home=home, issue=issue, deps=injected)
        except (RuntimeError, OrchestrationError, OSError, ValueError) as exc:
            detail = str(exc)
            code = "planner_unavailable" if "unavailable" in detail else "plan_failed"
            if detail in {"planner_unavailable", "plan_failed", "plan_invalid"}:
                code = detail
            return StageResult(
                StoryEvent.BLOCK,
                {"reason": code},
                charge_budget=not isinstance(exc, PreDispatchError),
            )
        _persist_graph(home, run_dir, ctx, graph, approval)
        return _planned(ctx, approval, graph, reused=False)

    return _port


def _fresh_approval(
    ctx: StageContext, *, root: Path, home: Path, issue: int, deps: Mapping[str, Any]
) -> tuple[Any | None, str]:
    change_id = deps.get("change_id") or _resolve_change_id(root, home, issue)
    if not isinstance(change_id, str) or not change_id:
        return None, "design_not_approved"
    checker = deps.get("design_checker") or _require_approved_design
    try:
        approval, problem = checker(
            repo_root=Path(root), issue=issue, change_id=change_id, home=Path(home)
        )
    except Exception:
        return None, "design_not_approved"
    if approval is None or problem is not None:
        return None, "design_not_approved"
    bound = _bound_digest(ctx)
    approval_digest = str(getattr(approval, "content_digest", "") or "")
    if not bound or (approval_digest and approval_digest != bound):
        return None, "design_not_approved"
    if not getattr(approval, "design_digest", None) or not getattr(approval, "merge_sha", None):
        return None, "design_not_approved"
    return approval, ""


def _resolve_change_id(root: Path, home: Path, issue: int) -> str | None:
    entry, problem = _load_verified_intake(Path(root), issue, Path(home))
    if problem is not None or entry is None:
        return None
    data, data_problem = _extract_draft_input(entry)
    if data_problem is not None or data is None:
        return None
    return _change_id_for(issue, data.title)


def _bound_digest(ctx: StageContext) -> str | None:
    for entry in ctx.ledger.fold():
        if entry.kind == "transition" and entry.fields.get("event") == "intake_accepted":
            evidence = entry.fields.get("evidence")
            if isinstance(evidence, Mapping) and isinstance(evidence.get("content_digest"), str):
                return str(evidence["content_digest"])
    suffix = ctx.story_id.rsplit("-", 1)[-1]
    return suffix if len(suffix) == 12 else None


def _reserved_run_dir(home: Path, ctx: StageContext) -> Path | None:
    try:
        run_dir = checked_state_path(home, f"repos/{ctx.identity.key}/runs/{ctx.story_id}")
    except ValueError:
        return None
    return run_dir if run_dir.is_dir() else None


def _load_persisted_graph(run_dir: Path, story_id: str) -> WorkGraph | bool | None:
    path = run_dir / _GRAPH_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    recorded = data.get("run_id")
    if recorded not in {None, story_id}:
        return False
    try:
        return WorkGraph.from_dict(data, allow_merge_only_owned_files=True)
    except (OrchestrationError, TypeError, ValueError, KeyError):
        return False


def _invoke_planner(
    ctx: StageContext, *, root: Path, home: Path, issue: int, deps: Mapping[str, Any]
) -> WorkGraph:
    planner = deps.get("planner")
    if callable(planner):
        planned = planner(ctx)
    else:
        planned = _live_plan(ctx, root=root, home=home, issue=issue)
    if isinstance(planned, WorkGraph):
        graph = planned
    elif isinstance(planned, Mapping):
        graph = WorkGraph.from_dict(planned)
    else:
        raise RuntimeError("plan_invalid")
    if not graph.nodes:
        raise RuntimeError("plan_invalid")
    return graph


def _live_plan(ctx: StageContext, *, root: Path, home: Path, issue: int) -> WorkGraph:
    api_key = resolve_api_key()
    if api_key is None:
        raise PreDispatchError("planner_unavailable")
    entry, problem = _load_verified_intake(Path(root), issue, Path(home))
    if problem is not None or entry is None:
        raise PreDispatchError("planner_unavailable")
    data, data_problem = _extract_draft_input(entry)
    if data_problem is not None or data is None or not data.goal.strip():
        raise PreDispatchError("plan_invalid")
    gateway = os.environ.get("VERDICT_GATEWAY", DEFAULT_GATEWAY)
    run_dir = _reserved_run_dir(home, ctx)
    if run_dir is None:
        raise PreDispatchError("planner_unavailable")
    try:
        selector = build_selector(gateway, scope="", prefer="claude")
    except GatewayDiscoveryError as exc:
        raise PreDispatchError("planner_unavailable") from exc
    events = EventLog(run_dir / "events.jsonl")
    return asyncio.run(
        plan_with_failover(
            data.goal,
            repo=Path(root),
            selector=selector,
            executor=DirectGatewayExecutor(base_url=gateway, api_key=api_key),
            classifier=FailureIntelligence(),
            events=events,
            planner_executor=DirectGatewayExecutor(base_url=gateway, api_key=api_key),
            run_dir=run_dir,
            spec=data.outcome,
            acceptance=data.acceptance_check,
        )
    )


def _persist_graph(
    home: Path, run_dir: Path, ctx: StageContext, graph: WorkGraph, approval: Any
) -> None:
    payload = {
        **graph.to_dict(),
        "run_id": ctx.story_id,
        "execution_base": ctx.execution_base,
        "design_digest": getattr(approval, "design_digest", ""),
        "merge_sha": getattr(approval, "merge_sha", ""),
        "content_digest": _bound_digest(ctx),
        "repository": ctx.identity.repository,
        "issue": ctx.issue,
    }
    relative = (run_dir / _GRAPH_FILE).relative_to(home)
    write_state_file(home, relative, json.dumps(payload, sort_keys=True, indent=2).encode())
    ctx.lease.append(
        "plan_recorded",
        {
            "run_id": ctx.story_id,
            "graph_digest": graph.digest(),
            "design_digest": payload["design_digest"],
            "execution_base": ctx.execution_base,
        },
    )


def _planned(ctx: StageContext, approval: Any, graph: WorkGraph, *, reused: bool) -> StageResult:
    return StageResult(
        StoryEvent.PLAN_CREATED,
        {
            "design_reverified": True,
            "content_digest": _bound_digest(ctx),
            "design_digest": getattr(approval, "design_digest", ""),
            "merge_sha": getattr(approval, "merge_sha", ""),
            "execution_base": ctx.execution_base,
            "graph_digest": graph.digest(),
            "run_id": ctx.story_id,
            "reused": reused,
        },
    )


Planner = Callable[[StageContext], WorkGraph]
