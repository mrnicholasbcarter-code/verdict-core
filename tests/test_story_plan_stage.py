"""PLAN stage wiring: approved design, reserved run, planner, resume."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.repository_identity import RepositoryIdentity, resolve_repository
from verdict.story_lifecycle.controller import Ports, StageResult, advance
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import build_ports, make_plan_port

DIGEST = "b" * 64
APPROVAL = SimpleNamespace(
    change_id="issue-42-widget",
    issue=42,
    pr_number=7,
    pr_url="https://github.com/acme/widgets/pull/7",
    merge_sha="d" * 40,
    design_digest="e" * 64,
    content_digest=DIGEST,
    tasks_fingerprint=(("1.1", False, "wire PLAN"),),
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


def _plan_deps(
    *,
    planner_calls: list[str],
    approval: Any = APPROVAL,
    problem: Any = None,
    planner: Any | None = None,
) -> dict[str, Any]:
    def _planner(ctx: Any) -> WorkGraph:
        planner_calls.append(ctx.story_id)
        if planner is not None:
            return planner(ctx)
        return _graph()

    return {
        "design_checker": lambda **_kwargs: (approval, problem),
        "change_id": APPROVAL.change_id,
        "planner": _planner,
    }


def _drive_to_plan(repo: Path, home: Path, plan_port: Any) -> tuple[Any, StageLedger]:
    starts: list[str] = []
    identity = resolve_repository(repo)

    def start_run(story_id: str) -> Any:
        starts.append(story_id)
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
        return None

    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages={StoryState.WAIT_APPROVAL: dispatch, StoryState.PLAN: dispatch},
    )
    result = None
    for _ in range(6):
        result = advance(repo, 42, ports=ports)
        if result.state in {StoryState.EXECUTE, StoryState.BLOCKED, StoryState.FAILED}:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_plan_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "verdict.story_run.resolve_repository",
        lambda path: RepositoryIdentity(Path(path), "acme", "widgets"),
    )
    ports = build_ports(
        5, home=tmp_path / "home", root=tmp_path, live_specify=True, live_deps_override={}
    )
    plan = ports.stage(StoryState.PLAN)
    assert not isinstance(plan, NotInstalled)
    assert callable(plan)


def test_plan_port_invokes_planner_and_persists_graph_in_reserved_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    planner_calls: list[str] = []
    ports = build_ports(
        42,
        home=home,
        root=repo,
        live_specify=True,
        live_deps_override={},
        plan_deps_override=_plan_deps(planner_calls=planner_calls),
    )
    # Binding still uses production intake; drive with injected ports instead.
    plan_port = make_plan_port(
        root=repo, home=home, issue=42, deps=_plan_deps(planner_calls=planner_calls)
    )
    result, ledger = _drive_to_plan(repo, home, plan_port)
    assert result.state is StoryState.EXECUTE
    assert planner_calls == [result.story_id]
    run_dir = home / "repos" / resolve_repository(repo).key / "runs" / result.story_id
    graph = json.loads((run_dir / "graph.json").read_text())
    assert graph["run_id"] == result.story_id
    assert graph["nodes"][0]["node_id"] == "widget"
    evidence = next(
        entry.fields["evidence"]
        for entry in ledger.fold()
        if entry.kind == "transition" and entry.fields.get("event") == "plan_created"
    )
    assert evidence["design_reverified"] is True
    assert evidence["content_digest"] == DIGEST
    assert evidence["design_digest"] == APPROVAL.design_digest
    assert evidence["execution_base"]
    assert ports.stage(StoryState.PLAN) is not None


def test_plan_restart_reuses_persisted_graph_without_replanning(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    planner_calls: list[str] = []

    plan_port = make_plan_port(
        root=repo, home=home, issue=42, deps=_plan_deps(planner_calls=planner_calls)
    )
    first, _ = _drive_to_plan(repo, home, plan_port)
    assert first.state is StoryState.EXECUTE
    assert planner_calls == [first.story_id]

    # Simulate interruption after graph persist but before PLAN_CREATED by
    # rewriting the ledger is out of scope; instead invoke the port again.
    from verdict.story_lifecycle.controller import StageContext
    from verdict.story_lifecycle.lease import StoryLease

    identity = resolve_repository(repo)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        ctx = StageContext(
            repo, identity, 42, first.story_id, StoryState.PLAN, ledger, lease, "a" * 40, "a" * 40
        )
        again = plan_port(ctx)
    assert again is not None
    assert again.event is StoryEvent.PLAN_CREATED
    assert planner_calls == [first.story_id]


def test_stale_approval_blocks_without_calling_planner(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    planner_calls: list[str] = []
    plan_port = make_plan_port(
        root=repo,
        home=home,
        issue=42,
        deps=_plan_deps(
            planner_calls=planner_calls,
            approval=None,
            problem=SimpleNamespace(status="stale", detail="design digest changed"),
        ),
    )
    result, ledger = _drive_to_plan(repo, home, plan_port)
    assert result.state is StoryState.BLOCKED
    assert planner_calls == []
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "design_not_approved"


def test_unavailable_planner_is_an_explicit_block(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    planner_calls: list[str] = []

    def _missing(_ctx: Any) -> WorkGraph:
        raise RuntimeError("planner_unavailable")

    plan_port = make_plan_port(
        root=repo,
        home=home,
        issue=42,
        deps=_plan_deps(planner_calls=planner_calls, planner=_missing),
    )
    result, ledger = _drive_to_plan(repo, home, plan_port)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "planner_unavailable"
    run_dir = home / "repos" / resolve_repository(repo).key / "runs" / result.story_id
    assert not (run_dir / "graph.json").exists()


def test_missing_plan_key_voids_preflight_debit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    deps = _plan_deps(planner_calls=[])
    del deps["planner"]
    monkeypatch.setattr("verdict.story_lifecycle.plan_stage.resolve_api_key", lambda: None)
    port = make_plan_port(root=repo, home=home, issue=42, deps=deps)
    result, ledger = _drive_to_plan(repo, home, port)
    assert result.state is StoryState.BLOCKED
    assert any(
        e.kind == "debit_void" and e.fields["reason"] == "planner_unavailable"
        for e in ledger.fold()
    )


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ("clean", None),
        ("clean", "Divergent issue text"),
        ("evidence", None),
        ("missing", None),
        ("design", None),
        ("task", None),
        ("oversize", None),
        ("intake", None),
    ],
)
def test_live_plan_binds_approved_files_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str | None, change: str
) -> None:
    from verdict.intake_record import VerifiedIntake
    from verdict.story_lifecycle import plan_stage as plan_stage_module

    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    files = {
        "proposal.md": "# Proposed widget",
        "design.md": "Use a durable widget ledger.",
        "tasks.md": "- [ ] 1.1 Verify widget recovery.",
        "specs/widget/spec.md": "The widget SHALL reject stale writes.",
    }
    if change == "oversize":
        files["design.md"] += "x" * sd._DESIGN_LIMIT_BYTES
    directory = repo / "openspec" / "changes" / APPROVAL.change_id
    for name, text in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit() -> str:
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "design",
            ],
            cwd=repo,
            check=True,
        )
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    approval = SimpleNamespace(
        **{
            **vars(APPROVAL),
            "merge_sha": commit(),
            "design_digest": sd._design_files_digest(files),
            "tasks_fingerprint": sd._task_item_fingerprints(files["tasks.md"]),
        }
    )
    if change == "missing":
        (directory / "proposal.md").unlink()
    elif change == "design":
        (directory / "design.md").write_text("Unapproved replacement")
    elif change == "task":
        (directory / "tasks.md").write_text("- [ ] 1.1 Replace widget.")
    elif change == "evidence":
        (directory / "tasks.md").write_text(files["tasks.md"] + "\nEvidence: UNAPPROVED PROSE")
    if change in {"missing", "design", "task", "evidence"}:
        commit()
    (directory / "design.md").write_text("DIRTY WORKTREE")
    entry = VerifiedIntake(
        seq=7,
        repository="acme/widgets",
        issue_number=42,
        status="accepted",
        decision_digest="a" * 64,
        decision={
            "title": "Widget",
            "labels": ["size:S"],
            "sections": {
                "goal": "Ship the approved widget",
                "outcome": outcome,
                "acceptance_check": "pytest tests/test_widget.py passes",
            },
            "content_digest": "c" * 64 if change == "intake" else DIGEST,
        },
    )
    captured: dict[str, Any] = {}

    async def fake_plan(goal: str, **kwargs: Any) -> WorkGraph:
        captured["goal"] = goal
        captured.update(kwargs)
        return _graph()

    monkeypatch.setattr(
        plan_stage_module, "_load_verified_intake", lambda *_args, **_kwargs: (entry, None)
    )
    monkeypatch.setattr(plan_stage_module, "resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(plan_stage_module, "build_selector", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        plan_stage_module, "DirectGatewayExecutor", lambda **_kwargs: SimpleNamespace()
    )
    monkeypatch.setattr(plan_stage_module, "plan_with_failover", fake_plan)
    plan_port = make_plan_port(
        root=repo,
        home=home,
        issue=42,
        deps={
            "design_checker": lambda **_kwargs: (approval, None),
            "change_id": approval.change_id,
        },
    )
    result, ledger = _drive_to_plan(repo, home, plan_port)
    if change not in {"clean", "evidence"}:
        assert result.state is StoryState.BLOCKED
        assert not captured
        assert any(e.kind == "debit_void" for e in ledger.fold())
        return
    assert result.state is StoryState.EXECUTE
    assert captured["goal"] == "Ship the approved widget"
    assert captured["acceptance"] == "pytest tests/test_widget.py passes"
    spec = captured["spec"]
    for text in files.values():
        assert text in spec
    assert "DIRTY WORKTREE" not in spec
    assert "UNAPPROVED PROSE" not in spec
    if outcome:
        assert outcome in spec and "UNTRUSTED" in spec


def test_plan_gateway_discovery_failure_voids_preflight_debit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.eligibility_report import GatewayDiscoveryError
    from verdict.story_lifecycle import plan_stage as plan_stage_module

    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    deps = _plan_deps(planner_calls=[])
    del deps["planner"]
    monkeypatch.setattr(plan_stage_module, "resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(
        plan_stage_module,
        "build_selector",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GatewayDiscoveryError("http://gateway", None)
        ),
    )
    port = make_plan_port(root=repo, home=home, issue=42, deps=deps)
    result, ledger = _drive_to_plan(repo, home, port)
    assert result.state is StoryState.BLOCKED
    assert any(
        e.kind == "debit_void" and e.fields["reason"] == "planner_unavailable"
        for e in ledger.fold()
    )


@pytest.mark.parametrize("capacity", [(), ("subscription",)])
def test_plan_stage_threads_capacity_to_build_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: tuple[str, ...]
) -> None:
    from verdict.orchestration.eligibility_report import GatewayDiscoveryError
    from verdict.story_lifecycle import plan_stage as plan_stage_module

    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    deps = _plan_deps(planner_calls=[])
    del deps["planner"]
    seen: list[dict[str, Any]] = []

    def fake_selector(*args: Any, **kwargs: Any) -> Any:
        seen.append({"args": args, "kwargs": kwargs})
        raise GatewayDiscoveryError("http://gateway", None)

    from verdict.intake_record import VerifiedIntake

    approval = deps["design_checker"]()[0]
    monkeypatch.setattr(
        plan_stage_module, "_change_id_for", lambda _issue, _title: approval.change_id
    )
    entry = VerifiedIntake(
        seq=7,
        repository="acme/widgets",
        issue_number=42,
        status="accepted",
        decision_digest="a" * 64,
        decision={
            "title": "Widget",
            "labels": ["size:S"],
            "sections": {
                "goal": "Ship the approved widget",
                "outcome": "done",
                "acceptance_check": "pytest passes",
            },
            "content_digest": approval.content_digest,
        },
    )
    monkeypatch.setattr(
        plan_stage_module, "_load_verified_intake", lambda *_args, **_kwargs: (entry, None)
    )
    monkeypatch.setattr(
        plan_stage_module, "_approved_planner_spec", lambda *_args, **_kwargs: "spec"
    )
    monkeypatch.setattr(plan_stage_module, "resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(plan_stage_module, "build_selector", fake_selector)
    port_kwargs: dict[str, Any] = {"root": repo, "home": home, "issue": 42, "deps": deps}
    if capacity:
        port_kwargs["capacity"] = capacity
    port = make_plan_port(**port_kwargs)
    _drive_to_plan(repo, home, port)
    assert len(seen) == 1
    assert seen[0]["kwargs"].get("capacity") == capacity
