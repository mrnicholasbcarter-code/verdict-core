"""Reusable worker-pack bench parts: task set, arm runner, baseline comparison.

RS1 imports these parts. They are the harness the research-stage bench design
named. FU1's fusion planner never landed this factoring, so the parts live
here and are not copied into the research bench.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verdict.context_pack import estimate_tokens


class BenchHarnessError(ValueError):
    """Malformed task set or arm result."""


def _require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BenchHarnessError(f"{name} is required")
    return value.strip()


@dataclass(frozen=True)
class BenchTask:
    """One closed-story node: pre-fix commit, objective, files, verification."""

    task_id: str
    story: str
    pre_fix_commit: str
    objective: str
    owned_files: tuple[str, ...]
    verification_command: tuple[str, ...]
    required_context: tuple[str, ...] = ()
    plan_nodes: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "story": self.story,
            "pre_fix_commit": self.pre_fix_commit,
            "objective": self.objective,
            "owned_files": list(self.owned_files),
            "verification_command": list(self.verification_command),
            "required_context": list(self.required_context),
            "plan_nodes": self.plan_nodes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BenchTask:
        if not isinstance(data, Mapping):
            raise BenchHarnessError("task must be an object")
        owned = data.get("owned_files")
        command = data.get("verification_command")
        if not isinstance(owned, list) or not owned:
            raise BenchHarnessError("owned_files are required")
        if not isinstance(command, list) or not command:
            raise BenchHarnessError("verification_command is required")
        if "plan_nodes" not in data:
            raise BenchHarnessError("plan_nodes is required")
        plan_nodes = data["plan_nodes"]
        if isinstance(plan_nodes, bool) or not isinstance(plan_nodes, int) or plan_nodes < 1:
            raise BenchHarnessError("plan_nodes must be a positive integer")
        required = data.get("required_context") or []
        if not isinstance(required, list):
            raise BenchHarnessError("required_context must be a list")
        return cls(
            task_id=_require_text(data.get("task_id"), "task_id"),
            story=_require_text(data.get("story"), "story"),
            pre_fix_commit=_require_text(data.get("pre_fix_commit"), "pre_fix_commit"),
            objective=_require_text(data.get("objective"), "objective"),
            owned_files=tuple(_require_text(item, "owned_file") for item in owned),
            verification_command=tuple(_require_text(item, "verification_arg") for item in command),
            required_context=tuple(_require_text(item, "required_context") for item in required),
            plan_nodes=plan_nodes,
        )


@dataclass(frozen=True)
class ArmResult:
    """One worker attempt on one task."""

    task_id: str
    arm: str
    passed: bool
    pack_text: str
    pack_tokens: int
    frontier_tokens: int
    free_tokens: int
    worker_route: str
    worker_budget: int
    verification_command: tuple[str, ...]
    citation_errors: int = 0
    repeated_findings: int = 0
    kept_findings: int = 0
    error: str = ""
    size_control_invalid: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "arm": self.arm,
            "passed": self.passed,
            "pack_tokens": self.pack_tokens,
            "frontier_tokens": self.frontier_tokens,
            "free_tokens": self.free_tokens,
            "worker_route": self.worker_route,
            "worker_budget": self.worker_budget,
            "verification_command": list(self.verification_command),
            "citation_errors": self.citation_errors,
            "repeated_findings": self.repeated_findings,
            "kept_findings": self.kept_findings,
            "error": self.error,
            "size_control_invalid": self.size_control_invalid,
        }


WorkerFn = Callable[[BenchTask, str, str, int], Mapping[str, Any]]


def load_task_set(path: Path) -> tuple[BenchTask, ...]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchHarnessError("task set is unreadable") from exc
    if not isinstance(data, Mapping):
        raise BenchHarnessError("task set must be an object")
    raw = data.get("tasks")
    if not isinstance(raw, list) or not raw:
        raise BenchHarnessError("task set is empty")
    tasks = tuple(BenchTask.from_dict(item) for item in raw)
    ids = [task.task_id for task in tasks]
    if len(ids) != len(set(ids)):
        raise BenchHarnessError("task ids must be unique")
    return tasks


def run_arm(
    task: BenchTask,
    *,
    arm: str,
    pack_text: str,
    worker_route: str,
    worker_budget: int,
    worker: WorkerFn,
) -> ArmResult:
    """Run one worker attempt with a given pack. The worker is injected."""
    if not worker_route.strip():
        raise BenchHarnessError("worker_route is required")
    if worker_budget < 1:
        raise BenchHarnessError("worker_budget must be positive")
    if task.plan_nodes < 2:
        raise BenchHarnessError("single-node plans skip the research bench")
    outcome = worker(task, pack_text, worker_route, worker_budget)
    if not isinstance(outcome, Mapping):
        raise BenchHarnessError("worker result must be an object")
    passed = outcome.get("passed")
    if not isinstance(passed, bool):
        raise BenchHarnessError("worker result must include boolean passed")
    frontier = outcome.get("frontier_tokens", 0)
    free = outcome.get("free_tokens", 0)
    if isinstance(frontier, bool) or not isinstance(frontier, int) or frontier < 0:
        raise BenchHarnessError("frontier_tokens must be a non-negative integer")
    if isinstance(free, bool) or not isinstance(free, int) or free < 0:
        raise BenchHarnessError("free_tokens must be a non-negative integer")
    return ArmResult(
        task_id=task.task_id,
        arm=arm,
        passed=passed,
        pack_text=pack_text,
        pack_tokens=estimate_tokens(pack_text) if pack_text else 0,
        frontier_tokens=frontier,
        free_tokens=free,
        worker_route=worker_route,
        worker_budget=worker_budget,
        verification_command=task.verification_command,
        citation_errors=int(outcome.get("citation_errors") or 0),
        repeated_findings=int(outcome.get("repeated_findings") or 0),
        kept_findings=int(outcome.get("kept_findings") or 0),
        error=str(outcome.get("error") or ""),
        size_control_invalid=bool(outcome.get("size_control_invalid")),
    )


def compare_arms(results: Sequence[ArmResult], *, baseline: str = "A") -> dict[str, Any]:
    """Pair arms on the same task and report per-task differences."""
    by_task: dict[str, dict[str, ArmResult]] = {}
    for row in results:
        by_task.setdefault(row.task_id, {})[row.arm] = row
    paired: list[dict[str, Any]] = []
    for task_id, arms in sorted(by_task.items()):
        base = arms.get(baseline)
        detail: dict[str, Any] = {
            "task_id": task_id,
            "arms": {k: v.to_dict() for k, v in arms.items()},
        }
        if base is not None:
            detail["delta_passed"] = {
                arm: int(row.passed) - int(base.passed)
                for arm, row in arms.items()
                if arm != baseline
            }
        paired.append(detail)
    return {"baseline": baseline, "tasks": paired, "task_count": len(paired)}
