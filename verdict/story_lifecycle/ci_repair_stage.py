"""CI_REPAIR stage: observe the red exact head and refuse unauthorized mutations."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.ci_repair_repro import (
    RepairPolicyError,
    reproduce_failure,
    require_repair_admission,
    rerun_checks,
)
from verdict.orchestration.ci_repair_store import CiRepairRecordError, record_ci_repair_exhausted
from verdict.orchestration.ci_repair_worktree import create_repair_worktree
from verdict.orchestration.deliver_service import read_delivery_record
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.repair_lineage import repair_head_from_ledger, walk_repair_lineage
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
        delivery_head = (record.integration_commit or "").lower()
        expected_head = repair_head_from_ledger(ctx.ledger, delivery_head=delivery_head)
        if expected_head is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "repair_chain_unverified"})
        snapshot = read_pr(record.pr_url, ctx=ctx, root=root, deps=injected)
        if snapshot is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "checks_unavailable"})
        live_head = str(snapshot.get("head_sha") or "").lower()
        if live_head != expected_head:
            if walk_repair_lineage(run_dir, delivery_head=delivery_head, target_head=live_head):
                expected_head = live_head
            else:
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
        check_reader = injected.get("repair_check_reader") or injected.get("check_reader")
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
        attempts_spent = injected.get("repair_attempts_spent")
        attempts_cap = injected.get("repair_attempts_cap")
        if (
            isinstance(attempts_spent, int)
            and not isinstance(attempts_spent, bool)
            and isinstance(attempts_cap, int)
            and not isinstance(attempts_cap, bool)
            and attempts_spent > attempts_cap
        ):
            return StageResult(
                StoryEvent.BLOCK,
                {"reason": "attempts_exhausted", "attempts_spent": attempts_spent, "passed": False},
            )
        flow_result = repair_flow(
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
        if (
            not rerun.passed
            and isinstance(attempts_spent, int)
            and not isinstance(attempts_spent, bool)
            and isinstance(attempts_cap, int)
            and not isinstance(attempts_cap, bool)
            and attempts_spent >= attempts_cap
        ):
            failure = {
                "head_sha": expected_head,
                "failed_checks": list(rerun.failed_checks),
                "classification": rerun.classification,
            }
            try:
                exhausted = record_ci_repair_exhausted(
                    run_dir,
                    attempts_spent=attempts_cap,
                    attempts_cap=attempts_cap,
                    last_failure=failure,
                    policy=policy,
                )
            except (CiRepairRecordError, ValueError, OSError):
                exhausted = {
                    "attempts_spent": attempts_cap,
                    "last_failure": failure,
                    "passed": False,
                }
            return StageResult(
                StoryEvent.BLOCK,
                {
                    "reason": "attempts_exhausted",
                    "attempts_spent": exhausted["attempts_spent"],
                    "last_failure": exhausted["last_failure"],
                    "passed": False,
                },
            )
        if not rerun.passed:
            return StageResult(
                StoryEvent.BLOCK,
                {
                    "reason": rerun.classification,
                    "rerun_classification": rerun.classification,
                    "failed_checks": list(rerun.failed_checks),
                    "reproduction_exit_code": reproduced.exit_code,
                    "reproduction_output_digest": reproduced.output_digest,
                    "worktree": str(worktree),
                },
            )
        new_head = _repair_head(
            flow_result, worktree=worktree, command_exec=command_exec, fallback=expected_head
        )
        branch = (record.branch or "").strip()
        if not branch:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        from verdict.story_lifecycle.effects import Effect, EffectGate

        gate = EffectGate(ctx.lease, ctx.identity.repository, issue)
        repair_effect = Effect(
            stage="CI_REPAIR",
            kind="repair_push",
            target=branch,
            ordinal=int(injected.get("repair_attempts_spent") or 0),
            identity={"branch": branch, "parent": expected_head, "head": new_head},
            retry_safety="content-addressed",
        )

        def _repair_dispatch(_identity: dict[str, Any]) -> dict[str, Any]:
            ok = _push_repair(
                injected,
                branch=branch,
                expected_head=expected_head,
                new_head=new_head,
                worktree=worktree,
                command_exec=command_exec,
            )
            return {"pushed": ok, "head": new_head}

        def _repair_reconcile(identity: dict[str, Any]) -> dict[str, Any] | None:
            reader = injected.get("repair_head_reader")
            live = reader(branch) if callable(reader) else None
            if str(live or "").lower() == new_head:
                return {"identity": identity, "state": "pushed", "head": new_head}
            return None

        pushed_result = gate.run(repair_effect, _repair_dispatch, _repair_reconcile)
        pushed = isinstance(pushed_result, Mapping) and (
            pushed_result.get("pushed") is True or pushed_result.get("state") == "pushed"
        )
        if pushed_result is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "effect_unconfirmed"})
        if not pushed:
            return StageResult(
                StoryEvent.BLOCK,
                {
                    "reason": "push_failed",
                    "rerun_classification": rerun.classification,
                    "worktree": str(worktree),
                },
            )

        def flow_field(name: str) -> Any:
            if isinstance(flow_result, Mapping):
                return flow_result.get(name)
            return getattr(flow_result, name, None)

        fixer_family = injected.get("fixer_family")
        if fixer_family is None:
            fixer_family = flow_field("fixer_family")
        if fixer_family is not None and (
            not isinstance(fixer_family, str) or not fixer_family.strip()
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_malformed"})
        repair_evidence = {
            "parent_head": expected_head,
            "new_head": new_head,
            "head_sha": new_head,
            "pushed": True,
            "rerun_classification": rerun.classification,
            "failed_checks": [],
            "reproduction_exit_code": reproduced.exit_code,
            "reproduction_output_digest": reproduced.output_digest,
            "worktree": str(worktree),
        }
        if isinstance(fixer_family, str):
            repair_evidence["fixer_family"] = fixer_family.strip().lower()
        if flow_field("fixer_families") is not None:
            # Persisted as reported; READY blocks on any entry it cannot resolve.
            repair_evidence["fixer_families"] = flow_field("fixer_families")
        return StageResult(StoryEvent.REPAIR_COMPLETED, repair_evidence)

    return _port


_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _result_parts(result: Any) -> tuple[int, str]:
    if isinstance(result, tuple) and len(result) == 2:
        code, output = result
        return int(code) if isinstance(code, int) and not isinstance(code, bool) else 1, str(output)
    code = getattr(result, "returncode", 0)
    if isinstance(code, bool) or not isinstance(code, int):
        code = 0 if result is None else 1
    return code, f"{getattr(result, 'stdout', '') or ''}{getattr(result, 'stderr', '') or ''}"


def _repair_head(result: Any, *, worktree: Path, command_exec: Any, fallback: str) -> str:
    if isinstance(result, str) and _SHA.fullmatch(result.strip().lower()):
        return result.strip().lower()
    if isinstance(result, Mapping):
        for key in ("new_head", "head", "head_sha", "commit", "sha"):
            value = str(result.get(key) or "").strip().lower()
            if _SHA.fullmatch(value):
                return value
    try:
        code, output = _result_parts(command_exec(("git", "rev-parse", "HEAD"), worktree))
    except Exception:
        code, output = 1, ""
    if code == 0:
        for line in reversed(output.strip().splitlines()):
            candidate = line.strip().lower()
            if _SHA.fullmatch(candidate):
                return candidate
    return fallback


def _push_repair(
    injected: Mapping[str, Any],
    *,
    branch: str,
    expected_head: str,
    new_head: str,
    worktree: Path,
    command_exec: Any,
) -> bool:
    push = injected.get("repair_push")
    try:
        if callable(push):
            result = push(
                branch=branch,
                head=new_head,
                new_head=new_head,
                expected=expected_head,
                expected_head=expected_head,
                worktree=worktree,
            )
        else:
            result = command_exec(
                [
                    "git",
                    "push",
                    f"--force-with-lease=refs/heads/{branch}:{expected_head}",
                    "origin",
                    f"{new_head}:refs/heads/{branch}",
                ],
                worktree,
            )
    except Exception:
        return False
    if isinstance(result, bool):
        return result
    if isinstance(result, Mapping) and result.get("pushed") is False:
        return False
    code, _output = _result_parts(result)
    return code == 0
