"""Production intake and exclusive run reservation for the story lifecycle."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.intake import IntakeExpectation, recheck_eligibility, verify_intake
from verdict.orchestration.ci_repair_repro import CiAdmission, RepairPolicy
from verdict.orchestration.deliver_service import DeliverOutcome, DeliverStatus, deliver_run
from verdict.orchestration.eligibility_report import parse_capacity_filter
from verdict.orchestration.spec_draft import (
    _build_live_specify_draft_deps,
    _make_approval_poll_port,
    _make_specify_draft_port,
    make_specify_boundary_port,
)
from verdict.repository_identity import RepositoryIdentity, resolve_repository
from verdict.story_lifecycle.budget import DEFAULT_BUDGET_CEILINGS
from verdict.story_lifecycle.ci_repair_stage import make_ci_repair_port as make_ci_repair_port
from verdict.story_lifecycle.closeout_stage import make_closeout_port as make_closeout_port
from verdict.story_lifecycle.controller import Ports, StagePort
from verdict.story_lifecycle.deliver_stage import make_deliver_port as make_deliver_port
from verdict.story_lifecycle.execute_stage import make_execute_port as make_execute_port
from verdict.story_lifecycle.machine import NotInstalled, StoryState
from verdict.story_lifecycle.plan_stage import make_plan_port as make_plan_port
from verdict.story_lifecycle.ready_stage import make_ready_port as make_ready_port
from verdict.story_lifecycle.repository import (
    RepositoryUnresolvedError,
    reserve_run,
    write_state_file,
)
from verdict.story_lifecycle.size_policy import story_policy
from verdict.story_lifecycle.verify_stage import make_verify_port as make_verify_port
from verdict.story_lifecycle.wait_checks_stage import make_wait_checks_port as make_wait_checks_port
from verdict.story_lifecycle.wait_merge_stage import make_wait_merge_port as make_wait_merge_port


@dataclass(frozen=True)
class StartedRun:
    outcome: str
    reason: str | None = None


class _IntakePort:
    """Adapter over the shared intake API; never reads intake files directly."""

    def __init__(self, *, repository: str, issue: int, home: Path, root: Path) -> None:
        self.repository = repository
        self.issue = issue
        self.home = home
        self.root = root

    def verify_intake(self, repository: str, issue: int) -> Mapping[str, Any]:
        entry = verify_intake(repository, issue, self.home)
        return {
            "status": entry.status,
            "seq": entry.seq,
            "decision_sha256": entry.decision_digest,
            "content_digest": entry.decision["content_digest"],
            "labels": entry.decision.get("labels"),
        }

    def recheck_eligibility(
        self, expected: object, authorize: Callable[[], Any]
    ) -> Mapping[str, Any]:
        if not isinstance(expected, Mapping):
            raise ValueError("intake_malformed")
        expectation = IntakeExpectation(
            seq=int(expected["seq"]), digest=str(expected["decision_sha256"])
        )

        def _authorize(confirmed: Any) -> Any:
            return authorize()

        result = recheck_eligibility(
            self.repository,
            self.issue,
            home=self.home,
            root=self.root,
            expected=expectation,
            authorize=_authorize,
        )
        if result.status == "eligible":
            return {"status": "accepted", "entry": result.entry}
        return {"status": result.reason or result.status, "detail": result.detail or result.reason}


def build_ports(
    issue: int,
    *,
    home: Path,
    root: Path,
    intake_checked_specify: bool = False,
    specify_draft: Mapping[str, Any] | None = None,
    live_specify: bool = False,
    live_deps_override: Mapping[str, Any] | None = None,
    plan_deps_override: Mapping[str, Any] | None = None,
    execute_deps_override: Mapping[str, Any] | None = None,
    verify_deps_override: Mapping[str, Any] | None = None,
    deliver_deps_override: Mapping[str, Any] | None = None,
    wait_checks_deps_override: Mapping[str, Any] | None = None,
    ready_deps_override: Mapping[str, Any] | None = None,
    ci_repair_deps_override: Mapping[str, Any] | None = None,
    wait_merge_deps_override: Mapping[str, Any] | None = None,
    closeout_deps_override: Mapping[str, Any] | None = None,
    capacity: tuple[str, ...] = (),
) -> Ports:
    """Build the controller ports for one issue without starting a run."""
    capacity = parse_capacity_filter(capacity)
    try:
        identity = resolve_repository(root)
    except (OSError, ValueError) as exc:
        raise RepositoryUnresolvedError(str(exc)) from exc

    def pinned_repository(path: Path) -> RepositoryIdentity:
        current = resolve_repository(path)
        if current.key != identity.key or current.root != identity.root:
            raise ValueError("origin_changed")
        return identity

    def start_run(story_id: str) -> StartedRun:
        pinned_repository(root)
        try:
            run_dir = reserve_run(home, identity.key, story_id)
        except FileExistsError:
            return StartedRun("BLOCKED", "run_already_exists")
        # Truthful reservation record: no workers exist (populated=0) and no run started yet.
        record = {
            "run_id": story_id,
            "repository": identity.repository,
            "issue_number": issue,
            "state": "reserved",
            "populated": 0,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        write_state_file(
            home,
            run_dir.relative_to(home) / "run.json",
            json.dumps(record, sort_keys=True).encode(),
        )
        return StartedRun("RESERVED", "run_directory_reserved")

    def reconcile_run(story_id: str) -> Mapping[str, Any] | None:
        from verdict.story_lifecycle.repository import checked_state_path

        if not story_id or Path(story_id).name != story_id:
            return None
        try:
            record_path = checked_state_path(home, f"repos/{identity.key}/runs/{story_id}/run.json")
            data = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (
            isinstance(data, dict)
            and data.get("run_id") == story_id
            and data.get("repository") == identity.repository
            and data.get("state") == "reserved"
            and data.get("populated") == 0
        ):
            return {"status": "reserved", "reason": "adopted_reserved_run"}
        return None

    specify: StagePort | NotInstalled = NotInstalled("specify")
    if intake_checked_specify:
        if specify_draft is None:
            specify = make_specify_boundary_port(home=home)
        else:
            specify = _make_specify_draft_port(home=home, deps=specify_draft)
    stages: dict[StoryState, StagePort] = {}
    ceilings = dict(DEFAULT_BUDGET_CEILINGS)
    if live_specify:
        shared = dict(live_deps_override or {})
        deps = (
            shared
            if live_deps_override is not None
            else {
                "live_factory": lambda goal: _build_live_specify_draft_deps(
                    root=root, home=home, issue=issue, goal=goal, capacity=capacity
                )
            }
        )
        specify = _make_specify_draft_port(home=home, deps=deps)
        stages[StoryState.WAIT_APPROVAL] = _make_approval_poll_port(
            root=root, home=home, issue=issue
        )
        stages[StoryState.PLAN] = make_plan_port(
            root=root, home=home, issue=issue, deps=plan_deps_override, capacity=capacity
        )
        stages[StoryState.EXECUTE] = make_execute_port(
            root=root, home=home, issue=issue, deps=execute_deps_override, capacity=capacity
        )
        stages[StoryState.VERIFY] = make_verify_port(
            root=root, home=home, issue=issue, deps=verify_deps_override
        )
        deliver_deps = dict(shared)
        if deliver_deps_override is not None:
            deliver_deps.update(deliver_deps_override)
        base_deliverer = deliver_deps.get("deliverer") or deliver_run

        def _live_deliverer(request: Any, **kwargs: Any) -> Any:
            outcome = base_deliverer(request, **kwargs)
            if isinstance(outcome, DeliverOutcome):
                if (
                    outcome.status is DeliverStatus.DELIVERED
                    and outcome.ready is not True
                    and outcome.ready_reason == "ci_red"
                    and outcome.pr_url
                ):
                    return replace(outcome, ready=True)
                return outcome
            if isinstance(outcome, Mapping):
                payload = dict(outcome)
                if (
                    str(payload.get("status") or "") == DeliverStatus.DELIVERED.value
                    and payload.get("ready") is not True
                    and str(payload.get("ready_reason") or "") == "ci_red"
                    and payload.get("pr_url")
                ):
                    payload["ready"] = True
                return payload
            return outcome

        deliver_deps["deliverer"] = _live_deliverer
        stages[StoryState.DELIVER] = make_deliver_port(
            root=root, home=home, issue=issue, deps=deliver_deps, capacity=capacity
        )
        wait_deps = dict(shared)
        if wait_checks_deps_override is not None:
            wait_deps.update(wait_checks_deps_override)
        stages[StoryState.WAIT_CHECKS] = make_wait_checks_port(
            root=root, home=home, issue=issue, deps=wait_deps
        )
        ready_deps = dict(shared)
        if ready_deps_override is not None:
            ready_deps.update(ready_deps_override)
        stages[StoryState.READY] = make_ready_port(
            root=root, home=home, issue=issue, deps=ready_deps
        )
        repair_deps = {"repair_policy": RepairPolicy(ci=CiAdmission(repair=True)), **shared}
        if ci_repair_deps_override is not None:
            repair_deps.update(ci_repair_deps_override)
        stages[StoryState.CI_REPAIR] = make_ci_repair_port(
            root=root, home=home, issue=issue, deps=repair_deps
        )
        stages[StoryState.WAIT_MERGE] = make_wait_merge_port(
            root=root, home=home, issue=issue, deps=wait_merge_deps_override
        )
        stages[StoryState.CLOSEOUT] = make_closeout_port(
            root=root, home=home, issue=issue, deps=closeout_deps_override
        )
        ceilings["wait_approval"] = 200
        ceilings["wait_checks"] = 200
        ceilings["ready"] = 200
        ceilings["wait_merge"] = 200
        ceilings["closeout"] = 200
    return Ports(
        intake=_IntakePort(repository=identity.repository, issue=issue, home=home, root=root),
        home=home,
        start_run=start_run,
        resolver=pinned_repository,
        reconcile_run=reconcile_run,
        specify=specify,
        stages=stages,
        budget_ceilings=ceilings,
        bind_policy=story_policy,
    )
