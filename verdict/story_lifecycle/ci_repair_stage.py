"""CI_REPAIR stage: observe the red exact head and refuse unauthorized mutations."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.ci_repair_repro import (
    RepairPolicyError,
    reproduce_failure,
    require_repair_admission,
    rerun_checks,
)
from verdict.orchestration.ci_repair_store import record_ci_repair_exhausted
from verdict.orchestration.ci_repair_worktree import create_repair_worktree
from verdict.orchestration.deliver_service import read_delivery_record
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.wait_checks_stage import read_checks, read_pr


def make_ci_repair_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Revalidate the red head and run only an explicitly admitted injected repair flow."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult:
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
        expected_head = (record.integration_commit or "").lower()
        snapshot = read_pr(record.pr_url, ctx=ctx, root=root, deps=injected)
        if snapshot is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        live_head = str(snapshot.get("head_sha") or "").lower()
        if live_head != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "head_moved"})
        observed = read_checks(live_head, ctx=ctx, root=root, deps=injected)
        if not isinstance(observed, Mapping):
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        if str(observed.get("head_sha") or "").lower() != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_stale"})
        policy = injected.get("repair_policy")
        try:
            require_repair_admission(policy)
        except RepairPolicyError:
            return StageResult(StoryEvent.BLOCK, {"reason": "repair_mutations_disabled"})
        command_exec = injected.get("repair_command_exec")
        command = injected.get("repair_command")
        create = injected.get("repair_worktree_create")
        repair_flow = injected.get("repair_flow")
        check_reader = injected.get("repair_check_reader")
        if (
            not callable(command_exec)
            or not isinstance(command, (list, tuple))
            or not callable(create)
            or not callable(repair_flow)
            or not callable(check_reader)
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "repair_ports_missing"})
        reproduced = reproduce_failure(command, cwd=root, command_exec=command_exec, policy=policy)
        if not reproduced.passed:
            return StageResult(
                StoryEvent.BLOCK,
                {
                    "reason": "local_reproduction_failed",
                    "exit_code": reproduced.exit_code,
                    "output_digest": reproduced.output_digest,
                },
            )
        worktree = create_repair_worktree(
            repo=root,
            head_sha=expected_head,
            worktree_root=run_dir / "repair-worktrees",
            create=create,
            policy=policy,
        )
        repair_flow(
            head_sha=expected_head,
            checks=observed,
            run_dir=run_dir,
            worktree=worktree,
            policy=policy,
        )
        check_results = check_reader(worktree)
        previous_failures = sum(
            str(item.get("conclusion") or "").lower() not in {"success", "neutral", "skipped"}
            for item in observed.get("checks", [])
            if isinstance(item, Mapping)
        )
        rerun = rerun_checks(check_results, previous_failures=previous_failures, policy=policy)
        attempts_spent = injected.get("repair_attempts_spent")
        attempts_cap = injected.get("repair_attempts_cap")
        if (
            not rerun.passed
            and isinstance(attempts_spent, int)
            and isinstance(attempts_cap, int)
            and attempts_spent == attempts_cap
        ):
            exhausted = record_ci_repair_exhausted(
                run_dir,
                attempts_spent=attempts_spent,
                attempts_cap=attempts_cap,
                last_failure={
                    "head_sha": expected_head,
                    "failed_checks": list(rerun.failed_checks),
                    "classification": rerun.classification,
                },
                policy=policy,
            )
            return StageResult(
                StoryEvent.BLOCK,
                {
                    "reason": "attempts_exhausted",
                    "attempts_spent": exhausted["attempts_spent"],
                    "last_failure": exhausted["last_failure"],
                    "passed": False,
                },
            )
        # A clean rerun is evidence only; publication remains out of this slice.
        return StageResult(
            StoryEvent.BLOCK,
            {
                "reason": "rerun_passed" if rerun.passed else rerun.classification,
                "rerun_classification": rerun.classification,
                "failed_checks": list(rerun.failed_checks),
                "reproduction_exit_code": reproduced.exit_code,
                "reproduction_output_digest": reproduced.output_digest,
                "worktree": str(worktree),
            },
        )

    return _port
