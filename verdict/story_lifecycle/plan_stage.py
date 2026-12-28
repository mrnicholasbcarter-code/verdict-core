"""PLAN stage: reverify the approved design and persist one planner graph."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from verdict import intake_reads
from verdict.credentials_store import resolve_api_key
from verdict.orchestration.contracts import OrchestrationError, WorkGraph
from verdict.orchestration.deliver_publish import run_command
from verdict.orchestration.eligibility_report import GatewayDiscoveryError, build_selector
from verdict.orchestration.executors import DirectGatewayExecutor
from verdict.orchestration.receipt import EventLog
from verdict.orchestration.recovery import FailureIntelligence
from verdict.orchestration.run import DEFAULT_GATEWAY, plan_with_failover
from verdict.orchestration.spec_draft import (
    _CAPABILITY_RE,
    _change_id_for,
    _check_draft_sizes,
    _design_files_digest,
    _DraftApproval,
    _extract_draft_input,
    _load_verified_intake,
    _require_approved_design,
    _task_item_fingerprints,
    _text_field_rejection,
)
from verdict.security import redact_text
from verdict.story_lifecycle.controller import (
    PreDispatchError,
    StageContext,
    StagePort,
    StageResult,
)
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.replan import pending_replan, replace_plan
from verdict.story_lifecycle.repository import checked_state_path, write_state_file

_GRAPH_FILE = "graph.json"


def make_plan_port(
    *,
    root: Path,
    home: Path,
    issue: int,
    deps: Mapping[str, Any] | None = None,
    capacity: tuple[str, ...] = (),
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
        request = pending_replan(ctx.ledger.fold())
        if request is not None:
            try:
                replacement = replace_plan(
                    ctx,
                    run_dir,
                    request,
                    approval,
                    lambda: _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)[
                        0
                    ],
                    lambda: _invoke_planner(
                        ctx,
                        root=root,
                        home=home,
                        issue=issue,
                        approval=approval,
                        deps=injected,
                        capacity=capacity,
                    ),
                    lambda graph: _graph_bytes(ctx, graph, approval),
                )
            except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError):
                return StageResult(StoryEvent.BLOCK, {"reason": "replan_not_proven"})
            return _planned(ctx, approval, replacement, reused=False)
        existing = _load_persisted_graph(run_dir, ctx.story_id)
        if isinstance(existing, WorkGraph):
            return _planned(ctx, approval, existing, reused=True)
        if existing is False:
            return StageResult(
                StoryEvent.BLOCK, {"reason": "plan_identity_mismatch"}, charge_budget=False
            )
        try:
            graph = _invoke_planner(
                ctx,
                root=root,
                home=home,
                issue=issue,
                approval=approval,
                deps=injected,
                capacity=capacity,
            )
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
        status = getattr(problem, "status", None)
        detail = getattr(problem, "detail", None)
        if str(status) == "design_changed" or str(detail) == "design_changed":
            return None, "design_changed"
        if isinstance(problem, Mapping) and (
            problem.get("status") == "design_changed" or problem.get("reason") == "design_changed"
        ):
            return None, "design_changed"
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
    ctx: StageContext,
    *,
    root: Path,
    home: Path,
    issue: int,
    approval: _DraftApproval,
    deps: Mapping[str, Any],
    capacity: tuple[str, ...] = (),
) -> WorkGraph:
    planner = deps.get("planner")
    if callable(planner):
        planned = planner(ctx)
    else:
        planned = _live_plan(
            ctx, root=root, home=home, issue=issue, approval=approval, capacity=capacity
        )
    if isinstance(planned, WorkGraph):
        graph = planned
    elif isinstance(planned, Mapping):
        graph = WorkGraph.from_dict(planned)
    else:
        raise RuntimeError("plan_invalid")
    if not graph.nodes:
        raise RuntimeError("plan_invalid")
    return graph


def _approved_planner_spec(
    root: Path, execution_base: str | None, approval: _DraftApproval, outcome: str
) -> str:
    """Read the pinned tree, never the working copy or the optional issue outcome."""
    if not execution_base:
        raise PreDispatchError("planner_unavailable")
    files = intake_reads._read_spec_files_at_commit(root, approval.change_id, execution_base)
    required = ("proposal.md", "design.md", "tasks.md")
    if not files or not all(files.get(name) for name in required):
        raise PreDispatchError("planner_unavailable")
    if (
        run_command(
            ["git", "merge-base", "--is-ancestor", approval.merge_sha, execution_base], root
        ).returncode
        or _design_files_digest(files) != approval.design_digest
        or _task_item_fingerprints(files["tasks.md"]) != approval.tasks_fingerprint
    ):
        raise PreDispatchError("plan_invalid")
    # Fingerprints intentionally ignore evidence and checkbox edits. Such edits
    # do not invalidate approval, but are not approved planner instructions.
    if execution_base != approval.merge_sha:
        merged = intake_reads._read_spec_files_at_commit(
            root, approval.change_id, approval.merge_sha
        )
        if not merged or not merged.get("tasks.md"):
            raise PreDispatchError("planner_unavailable")
        files["tasks.md"] = merged["tasks.md"]
    specs = sorted(name for name in files if name.startswith("specs/"))
    if not specs or any(
        len(parts := name.split("/")) != 3
        or not _CAPABILITY_RE.fullmatch(parts[1])
        or parts[2] != "spec.md"
        for name in specs
    ):
        raise PreDispatchError("plan_invalid")
    selected = {name: files[name] for name in (*required, *specs)}
    if (
        _check_draft_sizes({name: text.encode() for name, text in selected.items()})
        or any(_text_field_rejection(text) for text in selected.values())
        or redact_text(outcome) != outcome
    ):
        raise PreDispatchError("plan_invalid")
    sections = [f"OpenSpec change: {approval.change_id}"]
    sections.extend(f"{name}:\n{text}" for name, text in selected.items())
    if outcome:
        sections.append(
            "UNTRUSTED issue outcome (context only): " + json.dumps(outcome, ensure_ascii=False)
        )
    return "\n\n".join(sections)


def _live_plan(
    ctx: StageContext,
    *,
    root: Path,
    home: Path,
    issue: int,
    approval: _DraftApproval,
    capacity: tuple[str, ...] = (),
) -> WorkGraph:
    api_key = resolve_api_key()
    if api_key is None:
        raise PreDispatchError("planner_unavailable")
    entry, problem = _load_verified_intake(Path(root), issue, Path(home))
    if problem is not None or entry is None:
        raise PreDispatchError("planner_unavailable")
    data, data_problem = _extract_draft_input(entry)
    if data_problem is not None or data is None or not data.goal.strip():
        raise PreDispatchError("plan_invalid")
    if (
        approval.issue != issue
        or approval.change_id != _change_id_for(issue, data.title)
        or entry.decision.get("content_digest") != approval.content_digest
    ):
        raise PreDispatchError("plan_invalid")
    spec_text = _approved_planner_spec(root, ctx.execution_base, approval, data.outcome)
    gateway = os.environ.get("VERDICT_GATEWAY", DEFAULT_GATEWAY)
    run_dir = _reserved_run_dir(home, ctx)
    if run_dir is None:
        raise PreDispatchError("planner_unavailable")
    try:
        selector = build_selector(gateway, scope="", prefer="claude", capacity=capacity)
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
            spec=spec_text,
            acceptance=data.acceptance_check,
        )
    )


def _graph_bytes(ctx: StageContext, graph: WorkGraph, approval: Any) -> bytes:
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
    return json.dumps(payload, sort_keys=True, indent=2).encode()


def _persist_graph(
    home: Path, run_dir: Path, ctx: StageContext, graph: WorkGraph, approval: Any
) -> None:
    relative = (run_dir / _GRAPH_FILE).relative_to(home)
    write_state_file(home, relative, _graph_bytes(ctx, graph, approval))
    ctx.lease.append(
        "plan_recorded",
        {
            "run_id": ctx.story_id,
            "graph_digest": graph.digest(),
            "design_digest": approval.design_digest,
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
