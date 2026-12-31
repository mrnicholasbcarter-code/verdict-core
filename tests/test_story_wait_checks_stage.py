"""WAIT_CHECKS stage: exact-head GitHub checks, pending wait, and fail-closed drift."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.deliver_service import (
    DELIVERY_DIGEST_FILE,
    DELIVERY_FILE,
    DELIVERY_SCHEMA,
    DeliverOutcome,
    DeliverStatus,
)
from verdict.orchestration.run import GoldenRunResult
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, StageResult, advance
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import (
    build_ports,
    make_deliver_port,
    make_execute_port,
    make_plan_port,
    make_verify_port,
    make_wait_checks_port,
)

DIGEST = "b" * 64
HEAD = "f" * 40
APPROVAL = SimpleNamespace(
    change_id="issue-42-widget",
    issue=42,
    pr_number=7,
    pr_url="https://github.com/acme/widgets/pull/7",
    merge_sha="d" * 40,
    design_digest="e" * 64,
    content_digest=DIGEST,
    tasks_fingerprint=(("1.1", False, "wire WAIT_CHECKS"),),
)
PR_URL = "https://github.com/acme/widgets/pull/99"
BRANCH = "verdict/issue-42"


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


def _init_repo(path: Path) -> None:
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


class FakeIntake:
    def __init__(self, repository: str) -> None:
        self.repository = repository

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
            "labels": [],
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        authorize()
        return {"status": "accepted"}


def _plan_deps() -> dict[str, Any]:
    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "planner": lambda _ctx: _graph(),
    }


def _execute_deps() -> dict[str, Any]:
    def _runner(**kwargs: Any) -> GoldenRunResult:
        run_dir = Path(kwargs["runs_root"]) / str(kwargs["run_id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "at": "t", "type": "integrate", "data": {"commit": HEAD}})
            + "\n"
            + json.dumps(
                {
                    "seq": 2,
                    "at": "t",
                    "type": "run_finished",
                    "data": {"outcome": "COMPLETE", "integration_ref": HEAD},
                }
            )
            + "\n"
        )
        receipt_path = run_dir / "receipt.json"
        receipt_path.write_text(
            json.dumps(
                {
                    "schema": "verdict.receipt.v1",
                    "run_id": kwargs["run_id"],
                    "claimed_outcome": "COMPLETE",
                    "events_digest": "sha256:" + ("c" * 64),
                    "integration": {"ok": True},
                    "review": {"status": "PASS"},
                }
            )
        )
        return GoldenRunResult(run_dir, "COMPLETE", "ok", receipt_path)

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


def _verify_deps() -> dict[str, Any]:
    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "receipt_verifier": lambda *_args: [],
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
    }


def _file_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _write_delivery(run_dir: Path, *, story_id: str) -> None:
    payload = {
        "schema": DELIVERY_SCHEMA,
        "run_id": story_id,
        "issue_number": 42,
        "pr_url": PR_URL,
        "branch": BRANCH,
        "base_branch": "main",
        "integration_commit": HEAD,
        "receipt_digest": _file_digest(run_dir / "receipt.json"),
        "events_digest": _file_digest(run_dir / "events.jsonl"),
        "delivered_at": "2026-12-25T00:00:00Z",
        "created": True,
        "ready": True,
        "binding": "bound",
        "repository": "acme/widgets",
    }
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    (run_dir / DELIVERY_FILE).write_bytes(raw)
    (run_dir / DELIVERY_DIGEST_FILE).write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )


def _deliver_deps() -> dict[str, Any]:
    def _deliverer(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        binding = read_run_binding(Path(request.run_dir).name)
        if binding is None:
            return DeliverOutcome(
                DeliverStatus.REFUSED, reason="run_binding_missing", message="run_binding_missing"
            )
        _write_delivery(Path(request.run_dir), story_id=Path(request.run_dir).name)
        return DeliverOutcome(
            DeliverStatus.DELIVERED,
            pr_url=PR_URL,
            branch=BRANCH,
            integration_commit=HEAD,
            run_id=Path(request.run_dir).name,
            created=True,
            ready=True,
        )

    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "deliverer": _deliverer,
    }


def _wait_deps(**overrides: Any) -> dict[str, Any]:
    deps: dict[str, Any] = {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "pr_reader": lambda _pr_url: {
            "state": "OPEN",
            "head_sha": HEAD,
            "url": PR_URL,
            "is_draft": True,
        },
        "check_reader": lambda _head: {
            "state": "green",
            "head_sha": HEAD,
            "checks": [{"name": "lint", "status": "completed", "conclusion": "success"}],
        },
        "clock": lambda: 1_798_156_800.0,
        "ci_deadline_s": 3600,
        "ready_marker": lambda _url, _head: {"ready": True},
        "diff_digest_reader": lambda _base, _head: "sha256:" + ("d" * 64),
    }
    deps.update(overrides)
    return deps


def _drive(
    repo: Path,
    home: Path,
    *,
    wait_port: Any | None = None,
    stop_at: StoryState = StoryState.WAIT_CHECKS,
) -> tuple[Any, StageLedger]:
    identity = resolve_repository(repo)
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps())
    execute_port = make_execute_port(root=repo, home=home, issue=42, deps=_execute_deps())
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    deliver_port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps())

    def start_run(story_id: str) -> Any:
        run_dir = home / "repos" / identity.key / "runs" / story_id
        run_dir.mkdir(parents=True, exist_ok=True)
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
        if ctx.state is StoryState.EXECUTE:
            return execute_port(ctx)
        if ctx.state is StoryState.VERIFY:
            return verify_port(ctx)
        if ctx.state is StoryState.DELIVER:
            return deliver_port(ctx)
        if ctx.state is StoryState.WAIT_CHECKS and wait_port is not None:
            return wait_port(ctx)
        return None

    stages: dict[StoryState, Any] = {
        StoryState.WAIT_APPROVAL: dispatch,
        StoryState.PLAN: dispatch,
        StoryState.EXECUTE: dispatch,
        StoryState.VERIFY: dispatch,
        StoryState.DELIVER: dispatch,
    }
    if wait_port is not None:
        stages[StoryState.WAIT_CHECKS] = dispatch
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages=stages,
    )
    result = None
    for _ in range(14):
        result = advance(repo, 42, ports=ports)
        if result.state in {
            stop_at,
            StoryState.BLOCKED,
            StoryState.FAILED,
            StoryState.READY,
            StoryState.CI_REPAIR,
        }:
            if result.state is StoryState.WAIT_CHECKS and wait_port is None:
                break
            if result.state is not StoryState.WAIT_CHECKS or stop_at is StoryState.WAIT_CHECKS:
                break
            if wait_port is None:
                break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_wait_checks_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    ports = build_ports(
        5, home=tmp_path / "verdict-home", root=repo, live_specify=True, live_deps_override={}
    )
    wait = ports.stage(StoryState.WAIT_CHECKS)
    assert not isinstance(wait, NotInstalled)
    assert callable(wait)


def test_wait_checks_green_exact_head_reaches_ready_without_merge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    assert result.state is StoryState.READY
    green = next(
        entry
        for entry in reversed(ledger.fold())
        if entry.kind == "transition" and entry.fields.get("event") == "checks_green"
    )
    assert green.fields["evidence"]["head"] == HEAD
    assert green.fields["evidence"]["merge_authorized"] is False


def test_wait_checks_pending_stays_waiting(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            check_reader=lambda _head: {"state": "pending", "head_sha": HEAD, "checks": []}
        ),
    )
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is StoryState.WAIT_CHECKS
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "checks_green"
        for entry in ledger.fold()
    )


def test_wait_checks_red_moves_to_ci_repair(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            check_reader=lambda _head: {"state": "red", "head_sha": HEAD, "checks": []}
        ),
    )
    result, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.CI_REPAIR)
    assert result.state is StoryState.CI_REPAIR


def test_wait_checks_moved_head_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            pr_reader=lambda _pr_url: {
                "state": "OPEN",
                "head_sha": "a" * 40,
                "url": PR_URL,
                "is_draft": True,
            }
        ),
    )
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "head_moved"


def test_wait_checks_stale_check_head_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            check_reader=lambda _head: {
                "state": "green",
                "head_sha": "a" * 40,
                "checks": [{"name": "lint", "status": "completed", "conclusion": "success"}],
            }
        ),
    )
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "checks_stale"


def test_wait_checks_missing_delivery_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.WAIT_CHECKS)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    (run_dir / DELIVERY_FILE).unlink()
    (run_dir / DELIVERY_DIGEST_FILE).unlink()
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "evidence_missing"


def test_wait_checks_pending_times_out_after_delivery_deadline(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            check_reader=lambda _head: {"state": "pending", "head_sha": HEAD, "checks": []},
            clock=lambda: 1_798_156_800.0 + 3600,
        ),
    )
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "checks_timeout"


def test_wait_checks_closed_unmerged_pr_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            pr_reader=lambda _pr_url: {
                "state": "CLOSED",
                "head_sha": HEAD,
                "url": PR_URL,
                "is_draft": True,
            }
        ),
    )
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "pr_closed_unmerged"


def test_wait_checks_merged_pr_blocks_before_wait_merge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            pr_reader=lambda _pr_url: {
                "state": "MERGED",
                "head_sha": HEAD,
                "url": PR_URL,
                "is_draft": False,
            }
        ),
    )
    result, ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merge_observed_early"


def test_live_specify_installs_ready_and_ci_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    ports = build_ports(
        5, home=tmp_path / "verdict-home", root=repo, live_specify=True, live_deps_override={}
    )
    assert not isinstance(ports.stage(StoryState.READY), NotInstalled)
    assert not isinstance(ports.stage(StoryState.CI_REPAIR), NotInstalled)
    assert not isinstance(ports.stage(StoryState.WAIT_MERGE), NotInstalled)
    assert not isinstance(ports.stage(StoryState.CLOSEOUT), NotInstalled)
    assert ports.budget_ceilings["wait_checks"] >= 200
    assert ports.budget_ceilings["ready"] >= 200
    assert ports.budget_ceilings["wait_merge"] >= 200
    assert ports.budget_ceilings["closeout"] >= 200
