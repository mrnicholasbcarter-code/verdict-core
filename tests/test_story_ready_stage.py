"""READY stage: hold after green checks without authorizing merge."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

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
from verdict.story_lifecycle.controller import Ports, StageContext, StagePort, StageResult, advance
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import (
    build_ports,
    make_deliver_port,
    make_execute_port,
    make_plan_port,
    make_ready_port,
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
    tasks_fingerprint=(("1.1", False, "wire READY"),),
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


def _write_delivery(run_dir: Path, *, story_id: str) -> None:
    payload = {
        "schema": DELIVERY_SCHEMA,
        "run_id": story_id,
        "issue_number": 42,
        "pr_url": PR_URL,
        "branch": BRANCH,
        "base_branch": "main",
        "integration_commit": HEAD,
        "receipt_digest": "sha256:"
        + hashlib.sha256((run_dir / "receipt.json").read_bytes()).hexdigest(),
        "events_digest": "sha256:"
        + hashlib.sha256((run_dir / "events.jsonl").read_bytes()).hexdigest(),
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


def _observe_deps(**overrides: Any) -> dict[str, Any]:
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
        "ready_marker": lambda _url, _head: {"ready": True},
        "diff_digest_reader": lambda _base, _head: "sha256:" + ("d" * 64),
    }
    deps.update(overrides)
    return deps


def _drive(
    repo: Path,
    home: Path,
    *,
    ready_port: StagePort | None = None,
    wait_overrides: dict[str, Any] | None = None,
    stop_at: StoryState = StoryState.READY,
) -> tuple[Any, StageLedger]:
    identity = resolve_repository(repo)
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps())
    execute_port = make_execute_port(root=repo, home=home, issue=42, deps=_execute_deps())
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    deliver_port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps())
    wait_port = make_wait_checks_port(
        root=repo, home=home, issue=42, deps=_observe_deps(**(wait_overrides or {}))
    )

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
        if ctx.state is StoryState.WAIT_CHECKS:
            return wait_port(ctx)
        if ctx.state is StoryState.READY and ready_port is not None:
            return ready_port(ctx)
        return None

    stages: dict[StoryState, Any] = {
        StoryState.WAIT_APPROVAL: dispatch,
        StoryState.PLAN: dispatch,
        StoryState.EXECUTE: dispatch,
        StoryState.VERIFY: dispatch,
        StoryState.DELIVER: dispatch,
        StoryState.WAIT_CHECKS: dispatch,
    }
    if ready_port is not None:
        stages[StoryState.READY] = dispatch
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages=stages,
    )
    result = None
    for _ in range(16):
        result = advance(repo, 42, ports=ports)
        if result.state in {
            stop_at,
            StoryState.BLOCKED,
            StoryState.FAILED,
            StoryState.WAIT_MERGE,
            StoryState.CI_REPAIR,
        }:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_ready_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    ports = build_ports(
        5, home=tmp_path / "verdict-home", root=repo, live_specify=True, live_deps_override={}
    )
    ready = ports.stage(StoryState.READY)
    assert not isinstance(ready, NotInstalled)
    assert callable(ready)
    assert ports.budget_ceilings["wait_checks"] >= 8
    assert ports.budget_ceilings["ready"] >= 8


def test_ready_holds_without_merge_or_ready_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_observe_deps())
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.READY)
    assert result.state is StoryState.READY
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
        for entry in ledger.fold()
    )


@pytest.mark.parametrize("missing", ["head_at_start", "head_at_end", "raw_ref"])
def test_ready_requires_explicit_review_binding(tmp_path: Path, missing: str) -> None:
    from tests.test_story_lifecycle_remaining import _drive_ready_block

    def omit(run_dir: Path, _identity: Any) -> None:
        path = run_dir / "delivery-ready-evidence.json"
        evidence = json.loads(path.read_bytes())
        del evidence[missing]
        path.write_text(json.dumps(evidence))

    result, _ = _drive_ready_block(tmp_path, omit)
    assert result.state is StoryState.BLOCKED


def test_ready_moved_head_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.READY)
    assert first.state is StoryState.READY
    ready_port = make_ready_port(
        root=repo,
        home=home,
        issue=42,
        deps=_observe_deps(
            pr_reader=lambda _pr_url: {
                "state": "OPEN",
                "head_sha": "a" * 40,
                "url": PR_URL,
                "is_draft": True,
            }
        ),
    )
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "head_moved"


def test_ready_stale_approval_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    ready_port = make_ready_port(
        root=repo,
        home=home,
        issue=42,
        deps=_observe_deps(design_checker=lambda **_kwargs: (None, "design_not_approved")),
    )
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "design_not_approved"


def test_ready_missing_delivery_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.READY)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    (run_dir / DELIVERY_FILE).unlink()
    (run_dir / DELIVERY_DIGEST_FILE).unlink()
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_observe_deps())
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "evidence_missing"


@pytest.mark.parametrize("integration_commit", ["", "abc123"])
def test_ready_short_integration_head_blocks_as_missing_evidence(
    tmp_path: Path, integration_commit: str
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.READY)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    delivery_path = run_dir / DELIVERY_FILE
    payload = json.loads(delivery_path.read_text(encoding="utf-8"))
    payload["integration_commit"] = integration_commit
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    delivery_path.write_bytes(raw)
    (run_dir / DELIVERY_DIGEST_FILE).write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_observe_deps())
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "evidence_missing"


def test_ready_closed_pr_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    ready_port = make_ready_port(
        root=repo,
        home=home,
        issue=42,
        deps=_observe_deps(
            pr_reader=lambda _pr_url: {
                "state": "CLOSED",
                "head_sha": HEAD,
                "url": PR_URL,
                "is_draft": True,
            }
        ),
    )
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "pr_closed_unmerged"


def test_ready_count_resolver_requires_explicit_count() -> None:
    from verdict.story_lifecycle.ready_stage import _resolve_count

    assert _resolve_count(None) is None
    assert _resolve_count(0) == 0
    assert _resolve_count(True) is None
    assert _resolve_count(-1) is None
    assert _resolve_count("0") is None


def test_ready_fixer_family_is_recovered_from_repair_ledger() -> None:
    from types import SimpleNamespace

    from verdict.story_lifecycle.ready_stage import _fixer_families_from_ledger

    entry = SimpleNamespace(
        kind="transition",
        fields={"event": "repair_completed", "evidence": {"fixer_family": "  GPT  "}},
    )
    ctx = SimpleNamespace(ledger=SimpleNamespace(fold=lambda: [entry]))
    assert _fixer_families_from_ledger(cast(StageContext, ctx)) == {"gpt"}


def test_ready_red_checks_block(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.READY)
    assert first.state is StoryState.READY
    ready_port = make_ready_port(
        root=repo,
        home=home,
        issue=42,
        deps=_observe_deps(
            check_reader=lambda _head: {"state": "red", "head_sha": HEAD, "checks": []}
        ),
    )
    result, ledger = _drive(repo, home, ready_port=ready_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "checks_not_green"
