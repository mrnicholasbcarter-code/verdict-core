"""EXECUTE stage wiring: reserved run, persisted graph, checkpoint restore."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from verdict.orchestration.contracts import FailureClassification, WorkGraph, WorkNode
from verdict.orchestration.run import GoldenRunResult
from verdict.orchestration.runtime import NodeRun
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.checkpoint import SupervisorState
from verdict.story_lifecycle.controller import Ports, StageResult, advance
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import build_ports, make_execute_port, make_plan_port

DIGEST = "b" * 64
APPROVAL = SimpleNamespace(
    change_id="issue-42-widget",
    issue=42,
    pr_number=7,
    pr_url="https://github.com/acme/widgets/pull/7",
    merge_sha="d" * 40,
    design_digest="e" * 64,
    content_digest=DIGEST,
    tasks_fingerprint=(("1.1", False, "wire EXECUTE"),),
)


def _graph() -> WorkGraph:
    return WorkGraph(
        goal="implement the approved widget story",
        nodes=(
            WorkNode(
                "widget",
                "Implement the approved widget change",
                owned_files=("pkg/widget.py",),
                verification_command=("python", "-m", "pytest", "tests/test_widget.py"),
            ),
        ),
    )


def _init_repo(path: Path) -> str:
    path.mkdir()
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/acme/widgets.git"],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
    ):
        subprocess.run(["git", *args], cwd=path, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


class FakeIntake:
    def __init__(self, repository: str) -> None:
        self.repository = repository

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        assert repository == self.repository
        assert issue == 42
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
            "labels": [],
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        return {"status": "accepted", "authorized": authorize()}


def _plan_deps(planner_calls: list[str]) -> dict[str, Any]:
    def _planner(ctx: Any) -> WorkGraph:
        planner_calls.append(ctx.story_id)
        return _graph()

    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "planner": _planner,
    }


def _execute_deps(
    *,
    runner_calls: list[dict[str, Any]],
    outcome: str = "COMPLETE",
    reason: str = "ok",
    before_run: Any | None = None,
) -> dict[str, Any]:
    def _runner(**kwargs: Any) -> GoldenRunResult:
        runner_calls.append(dict(kwargs))
        if before_run is not None:
            before_run(kwargs)
        run_dir = Path(kwargs["runs_root"]) / str(kwargs["run_id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = run_dir / "receipt.json"
        events_path = run_dir / "events.jsonl"
        if outcome == "COMPLETE":
            events_path.write_text('{"type":"run_finished","data":{"outcome":"COMPLETE"}}\n')
            receipt_path.write_text(
                json.dumps(
                    {
                        "schema": "verdict.receipt.v1",
                        "claimed_outcome": "COMPLETE",
                        "events_digest": "sha256:" + ("c" * 64),
                    }
                )
            )
        return GoldenRunResult(run_dir, outcome, reason, receipt_path)

    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "runner": _runner,
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
    }


def _drive(
    repo: Path,
    home: Path,
    *,
    plan_port: Any,
    execute_port: Any | None = None,
    stop_at: StoryState = StoryState.EXECUTE,
) -> tuple[Any, StageLedger]:
    identity = resolve_repository(repo)

    def start_run(story_id: str) -> Any:
        run_dir = home / "repos" / identity.key / "runs" / story_id
        run_dir.mkdir(parents=True)
        return SimpleNamespace(outcome="RESERVED", reason="run_directory_reserved")

    def dispatch(ctx: Any) -> StageResult | None:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {})
        if ctx.state is StoryState.WAIT_APPROVAL:
            return StageResult(
                StoryEvent.DESIGN_APPROVED,
                {"merge_sha": APPROVAL.merge_sha, "design_digest": APPROVAL.design_digest},
            )
        if ctx.state is StoryState.PLAN:
            return plan_port(ctx)
        if ctx.state is StoryState.EXECUTE and execute_port is not None:
            return execute_port(ctx)
        return None

    stages: dict[StoryState, Any] = {StoryState.WAIT_APPROVAL: dispatch, StoryState.PLAN: dispatch}
    if execute_port is not None:
        stages[StoryState.EXECUTE] = dispatch
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages=stages,
    )
    result = None
    for _ in range(8):
        result = advance(repo, 42, ports=ports)
        if result.state in {stop_at, StoryState.BLOCKED, StoryState.FAILED, StoryState.VERIFY}:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_execute_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.repository_identity import RepositoryIdentity

    monkeypatch.setattr(
        "verdict.story_run.resolve_repository",
        lambda path: RepositoryIdentity(Path(path), "acme", "widgets"),
    )
    ports = build_ports(
        5, home=tmp_path / "home", root=tmp_path, live_specify=True, live_deps_override={}
    )
    execute = ports.stage(StoryState.EXECUTE)
    assert not isinstance(execute, NotInstalled)
    assert callable(execute)


def test_execute_invokes_golden_path_with_reserved_run_and_persisted_graph(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    planner_calls: list[str] = []
    runner_calls: list[dict[str, Any]] = []
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps(planner_calls))
    execute_port = make_execute_port(
        root=repo, home=home, issue=42, deps=_execute_deps(runner_calls=runner_calls)
    )
    result, ledger = _drive(
        repo, home, plan_port=plan_port, execute_port=execute_port, stop_at=StoryState.VERIFY
    )
    assert result.state is StoryState.VERIFY
    assert len(runner_calls) == 1
    call = runner_calls[0]
    assert call["run_id"] == result.story_id
    identity = resolve_repository(repo)
    assert Path(call["runs_root"]) == home / "repos" / identity.key / "runs"
    assert call["graph"].nodes[0].node_id == "widget"
    assert call["checkpoint_restore"] is not None
    completed = next(entry for entry in ledger.fold() if entry.kind == "run_completed")
    assert completed.fields["status"] == "COMPLETE"
    assert completed.fields["run_id"] == result.story_id


def test_execute_missing_graph_blocks_without_dispatch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    runner_calls: list[dict[str, Any]] = []
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    first, _ = _drive(repo, home, plan_port=plan_port, stop_at=StoryState.EXECUTE)
    assert first.state is StoryState.EXECUTE
    identity = resolve_repository(repo)
    graph_path = home / "repos" / identity.key / "runs" / first.story_id / "graph.json"
    graph_path.unlink()
    execute_port = make_execute_port(
        root=repo, home=home, issue=42, deps=_execute_deps(runner_calls=runner_calls)
    )
    result, ledger = _drive(
        repo, home, plan_port=plan_port, execute_port=execute_port, stop_at=StoryState.BLOCKED
    )
    assert result.state is StoryState.BLOCKED
    assert runner_calls == []
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "plan_missing"


def test_execute_restores_checkpoint_before_dispatch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    first, _ = _drive(repo, home, plan_port=plan_port, stop_at=StoryState.EXECUTE)
    identity = resolve_repository(repo)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
    node = NodeRun(
        WorkNode(
            "widget",
            "Implement the approved widget change",
            owned_files=("pkg/widget.py",),
            verification_command=("python", "-m", "pytest", "tests/test_widget.py"),
        )
    )
    node.attempt = 2
    node.excluded_routes = {"paid/x"}
    node.excluded_pools = {"pool-a"}
    node.failures = [FailureClassification("timeout", "REROUTE", 4, "route", "detail")]
    node.salvage_poisoned = True
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        from verdict.story_lifecycle.checkpoint import checkpoint

        checkpoint(
            lease, {"widget": node}, {"ctrl-1"}, SupervisorState(1, 1_900_000_000.0), {"execute": 1}
        )

    restored: list[dict[str, Any]] = []

    def _before(kwargs: dict[str, Any]) -> None:
        nodes = {
            "widget": NodeRun(
                WorkNode(
                    "widget",
                    "Implement the approved widget change",
                    owned_files=("pkg/widget.py",),
                    verification_command=("python", "-m", "pytest", "tests/test_widget.py"),
                )
            )
        }
        ids: set[str] = set()
        supervisor = SupervisorState(0, 0.0)
        kwargs["checkpoint_restore"](nodes, ids, supervisor)
        restored.append(
            {
                "attempt": nodes["widget"].attempt,
                "excluded_routes": set(nodes["widget"].excluded_routes),
                "excluded_pools": set(nodes["widget"].excluded_pools),
                "salvage_poisoned": nodes["widget"].salvage_poisoned,
                "ids": set(ids),
                "restarts": supervisor.restart_count,
                "deadline": supervisor.deadline,
            }
        )

    runner_calls: list[dict[str, Any]] = []
    execute_port = make_execute_port(
        root=repo,
        home=home,
        issue=42,
        deps=_execute_deps(runner_calls=runner_calls, before_run=_before),
    )
    result, _ = _drive(
        repo, home, plan_port=plan_port, execute_port=execute_port, stop_at=StoryState.VERIFY
    )
    assert result.state is StoryState.VERIFY
    assert restored == [
        {
            "attempt": 2,
            "excluded_routes": {"paid/x"},
            "excluded_pools": {"pool-a"},
            "salvage_poisoned": True,
            "ids": {"ctrl-1"},
            "restarts": 1,
            "deadline": 1_900_000_000.0,
        }
    ]


def test_execute_unrestorable_checkpoint_blocks_without_dispatch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    first, _ = _drive(repo, home, plan_port=plan_port, stop_at=StoryState.EXECUTE)
    identity = resolve_repository(repo)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        lease.append(
            "checkpoint",
            {
                "nodes": {"other": {}},
                "processed_control_ids": [],
                "supervisor_restarts": 0,
                "deadline": 1.0,
                "counters": {},
            },
        )

    runner_calls: list[dict[str, Any]] = []

    def _before(kwargs: dict[str, Any]) -> None:
        nodes = {
            "widget": NodeRun(
                WorkNode(
                    "widget",
                    "Implement the approved widget change",
                    owned_files=("pkg/widget.py",),
                    verification_command=("python", "-m", "pytest", "tests/test_widget.py"),
                )
            )
        }
        kwargs["checkpoint_restore"](nodes, set(), SupervisorState(0, 0.0))

    execute_port = make_execute_port(
        root=repo,
        home=home,
        issue=42,
        deps=_execute_deps(runner_calls=runner_calls, before_run=_before),
    )
    result, blocked = _drive(
        repo, home, plan_port=plan_port, execute_port=execute_port, stop_at=StoryState.BLOCKED
    )
    assert result.state is StoryState.BLOCKED
    reason = next(entry for entry in reversed(blocked.fold()) if entry.kind == "transition")
    assert reason.fields["reason"] == "checkpoint_unrestorable"


def test_execute_completed_run_is_not_redispatched(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    runner_calls: list[dict[str, Any]] = []
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    first, _ = _drive(repo, home, plan_port=plan_port, stop_at=StoryState.EXECUTE)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    (run_dir / "events.jsonl").write_text('{"type":"run_finished"}\n')
    (run_dir / "receipt.json").write_text(
        json.dumps({"schema": "verdict.receipt.v1", "claimed_outcome": "COMPLETE"})
    )
    execute_port = make_execute_port(
        root=repo, home=home, issue=42, deps=_execute_deps(runner_calls=runner_calls)
    )
    result, ledger = _drive(
        repo, home, plan_port=plan_port, execute_port=execute_port, stop_at=StoryState.VERIFY
    )
    assert result.state is StoryState.VERIFY
    assert runner_calls == []
    completed = next(entry for entry in ledger.fold() if entry.kind == "run_completed")
    assert completed.fields["status"] == "COMPLETE"


def test_missing_execute_key_voids_preflight_debit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    deps = _execute_deps(runner_calls=[])
    del deps["runner"]
    monkeypatch.setattr("verdict.story_lifecycle.execute_stage.resolve_api_key", lambda: None)
    plan = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    port = make_execute_port(root=repo, home=home, issue=42, deps=deps)
    result, ledger = _drive(
        repo, home, plan_port=plan, execute_port=port, stop_at=StoryState.BLOCKED
    )
    assert result.state is StoryState.BLOCKED
    assert any(
        e.kind == "debit_void" and e.fields["reason"] == "execute_unavailable"
        for e in ledger.fold()
    )


def test_execute_gateway_discovery_failure_voids_preflight_debit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.eligibility_report import GatewayDiscoveryError
    from verdict.story_lifecycle import execute_stage as execute_stage_module

    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    deps = _execute_deps(runner_calls=[])
    del deps["runner"]
    monkeypatch.setattr(execute_stage_module, "resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(
        execute_stage_module,
        "build_selector",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GatewayDiscoveryError("http://gateway", None)
        ),
    )
    plan = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    port = make_execute_port(root=repo, home=home, issue=42, deps=deps)
    result, ledger = _drive(
        repo, home, plan_port=plan, execute_port=port, stop_at=StoryState.BLOCKED
    )
    assert result.state is StoryState.BLOCKED
    assert any(
        e.kind == "debit_void" and e.fields["reason"] == "execute_unavailable"
        for e in ledger.fold()
    )


@pytest.mark.parametrize("capacity", [(), ("subscription",)])
def test_execute_stage_threads_capacity_to_build_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: tuple[str, ...]
) -> None:
    from verdict.orchestration.eligibility_report import GatewayDiscoveryError
    from verdict.story_lifecycle import execute_stage as execute_stage_module

    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    deps = _execute_deps(runner_calls=[])
    del deps["runner"]
    seen: list[dict[str, Any]] = []

    def fake_selector(*args: Any, **kwargs: Any) -> Any:
        seen.append({"args": args, "kwargs": kwargs})
        raise GatewayDiscoveryError("http://gateway", None)

    monkeypatch.setattr(execute_stage_module, "resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(execute_stage_module, "build_selector", fake_selector)
    plan = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps([]))
    port_kwargs: dict[str, Any] = {"root": repo, "home": home, "issue": 42, "deps": deps}
    if capacity:
        port_kwargs["capacity"] = capacity
    port = make_execute_port(**port_kwargs)
    _drive(repo, home, plan_port=plan, execute_port=port, stop_at=StoryState.BLOCKED)
    assert len(seen) == 1
    assert seen[0]["kwargs"].get("capacity") == capacity
