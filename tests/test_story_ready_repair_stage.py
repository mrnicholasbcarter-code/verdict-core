"""READY and CI_REPAIR stages: exact-head revalidation without merge or repair writes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.test_story_wait_checks_stage import HEAD, FakeIntake, _drive, _init_repo, _wait_deps
from verdict.orchestration.ci_repair_repro import CiAdmission, RepairPolicy
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, advance
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryState
from verdict.story_run import make_ci_repair_port, make_ready_port, make_wait_checks_port


def _resume(repo: Path, home: Path, stage: StoryState, port: Any) -> Any:
    identity = resolve_repository(repo)

    def start_run(_story_id: str) -> Any:
        raise AssertionError("resume must not start a second run")

    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        stages={stage: port},
    )
    return advance(repo, 42, ports=ports), identity


def test_ready_green_checks_do_not_authorize_merge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_wait_deps())
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    assert first.state is StoryState.READY
    result, identity = _resume(repo, home, StoryState.READY, ready_port)
    assert result.state is StoryState.READY
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
        for entry in ledger.fold()
    )


def _write_evidence(
    run_dir: Path, *, repository: str, head: str = HEAD, review_status: str = "PASS"
) -> None:
    import hashlib

    raw_payload = {
        "head": head,
        "manifest": {"coverage": {"selected": ["pkg/widget.py"], "completed": ["pkg/widget.py"]}},
    }
    raw = (json.dumps(raw_payload, sort_keys=True) + "\n").encode()
    raw_path = run_dir / "review-raw.json"
    raw_path.write_bytes(raw)
    payload = {
        "schema": "verdict.delivery-ready-evidence/v1",
        "repository": repository,
        "pr_url": "https://github.com/acme/widgets/pull/99",
        "head_sha": head,
        "reviewer_route": "review/other-family",
        "reviewer_family": "other",
        "review_status": review_status,
        "review_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "raw_ref": str(raw_path),
        "head_at_start": head,
        "head_at_end": head,
        "diff_digest": "sha256:" + ("d" * 64),
        "findings_lost": 0,
        "unresolved_findings": 0,
        "producer_families": ["producer"],
        "fixer_families": [],
        "checks": [{"name": "lint", "status": "completed", "conclusion": "success"}],
        "collected_at": "2026-12-25T00:00:00Z",
        "ci_polls": 1,
    }
    (run_dir / "delivery-ready-evidence.json").write_text(
        json.dumps(payload) + "\n", encoding="utf-8"
    )


def test_ready_persisted_review_evidence_starts_merge_wait(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_wait_deps())
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    _write_evidence(run_dir, repository=identity.repository)
    result, _identity = _resume(repo, home, StoryState.READY, ready_port)
    assert result.state is StoryState.WAIT_MERGE
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    started = next(
        entry
        for entry in reversed(ledger.fold())
        if entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
    )
    assert started.fields["evidence"]["merge_authorized"] is False
    assert started.fields["evidence"]["head"] == HEAD


def test_ready_failed_review_evidence_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_wait_deps())
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    _write_evidence(run_dir, repository=identity.repository, review_status="FAIL")
    result, _identity = _resume(repo, home, StoryState.READY, ready_port)
    assert result.state is StoryState.BLOCKED
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "review_not_passed"


def test_ready_stale_review_evidence_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=_wait_deps())
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    _write_evidence(run_dir, repository=identity.repository, head="e" * 40)
    result, _identity = _resume(repo, home, StoryState.READY, ready_port)
    assert result.state is StoryState.BLOCKED
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "checks_stale"


def test_ready_review_evidence_starts_merge_wait_without_merge_authority(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    ready_port = make_ready_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(readiness_checker=lambda _record, _checks: {"ready": True}),
    )
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    assert first.state is StoryState.READY
    result, identity = _resume(repo, home, StoryState.READY, ready_port)
    assert result.state is StoryState.WAIT_MERGE
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    started = next(
        entry
        for entry in reversed(ledger.fold())
        if entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
    )
    assert started.fields["evidence"]["head"] == HEAD
    assert started.fields["evidence"]["merge_authorized"] is False


def test_ci_repair_blocks_without_mutation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    red = {
        "state": "red",
        "head_sha": HEAD,
        "checks": [{"name": "lint", "status": "completed", "conclusion": "failure"}],
    }
    wait_port = make_wait_checks_port(
        root=repo, home=home, issue=42, deps=_wait_deps(check_reader=lambda _head: red)
    )
    repair_port = make_ci_repair_port(
        root=repo, home=home, issue=42, deps=_wait_deps(check_reader=lambda _head: red)
    )
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.CI_REPAIR)
    assert first.state is StoryState.CI_REPAIR
    result, identity = _resume(repo, home, StoryState.CI_REPAIR, repair_port)
    assert result.state is StoryState.BLOCKED
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "repair_mutations_disabled"


def test_ci_repair_enabled_policy_runs_injected_primitives(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    red = {
        "state": "red",
        "head_sha": HEAD,
        "checks": [{"name": "lint", "status": "completed", "conclusion": "failure"}],
    }
    calls: list[str] = []
    policy = RepairPolicy(ci=CiAdmission(repair=True))

    def repair_flow(**_kwargs: Any) -> None:
        calls.append("repair")

    def create_worktree(_head: str, destination: Path) -> Path:
        calls.append("worktree")
        destination.mkdir(parents=True)
        return destination

    def read_repair_checks(_worktree: Path) -> Any:
        calls.append("rerun")
        return red["checks"]

    deps = _wait_deps(
        check_reader=lambda _head: red,
        repair_policy=policy,
        repair_command=["pytest", "-q"],
        repair_command_exec=lambda _argv, _cwd: (0, "passed locally"),
        repair_worktree_create=create_worktree,
        repair_flow=repair_flow,
        repair_check_reader=read_repair_checks,
    )
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=deps)
    repair_port = make_ci_repair_port(root=repo, home=home, issue=42, deps=deps)
    _first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.CI_REPAIR)
    result, identity = _resume(repo, home, StoryState.CI_REPAIR, repair_port)
    assert result.state is StoryState.BLOCKED
    assert calls == ["worktree", "repair", "rerun"]
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "no_progress"


def test_ci_repair_success_pushes_and_returns_repair_completed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    red = {
        "state": "red",
        "head_sha": HEAD,
        "checks": [{"name": "lint", "status": "completed", "conclusion": "failure"}],
    }
    green = [{"name": "lint", "status": "completed", "conclusion": "success"}]
    policy = RepairPolicy(ci=CiAdmission(repair=True))
    new_head = "1" * 40
    commands: list[tuple[str, ...]] = []

    def command_exec(argv: Any, _cwd: Path) -> tuple[int, str]:
        commands.append(tuple(argv))
        return (0, "passed")

    def repair_flow(**_kwargs: Any) -> dict[str, str]:
        return {"head": new_head, "fixer_family": "GPT"}

    deps = _wait_deps(
        check_reader=lambda _head: red,
        repair_policy=policy,
        repair_command=["pytest", "-q"],
        repair_command_exec=command_exec,
        repair_worktree_create=lambda _head, destination: (
            destination.mkdir(parents=True) or destination
        ),
        repair_flow=repair_flow,
        check_reader_repair=None,
        repair_check_reader=lambda _worktree: green,
    )
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=deps)
    repair_port = make_ci_repair_port(root=repo, home=home, issue=42, deps=deps)
    _first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.CI_REPAIR)
    result, identity = _resume(repo, home, StoryState.CI_REPAIR, repair_port)
    assert result.state is StoryState.WAIT_CHECKS
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    done = next(
        entry
        for entry in reversed(ledger.fold())
        if entry.kind == "transition" and entry.fields.get("event") == "repair_completed"
    )
    assert done.fields["evidence"]["pushed"] is True
    assert done.fields["evidence"]["new_head"] == new_head
    assert done.fields["evidence"]["fixer_family"] == "gpt"
    assert any(cmd[:2] == ("git", "push") for cmd in commands)
    from verdict.orchestration.deliver_service import read_delivery_record

    record = read_delivery_record(home / "repos" / identity.key / "runs" / result.story_id)
    assert record is not None and record.integration_commit == HEAD

    live_checks = [{"name": "lint", "status": "completed", "conclusion": "success"}]
    wait_port = make_wait_checks_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            pr_reader=lambda _url: {"state": "OPEN", "head_sha": new_head},
            check_reader=lambda _head: {
                "state": "green",
                "head_sha": new_head,
                "checks": live_checks,
            },
        ),
    )
    checked, _identity = _resume(repo, home, StoryState.WAIT_CHECKS, wait_port)
    assert checked.state is StoryState.READY


def test_ci_repair_third_attempt_stops_before_running(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    red = {
        "state": "red",
        "head_sha": HEAD,
        "checks": [{"name": "lint", "status": "completed", "conclusion": "failure"}],
    }
    policy = RepairPolicy(ci=CiAdmission(repair=True))
    calls: list[str] = []

    def repair_flow(**_kwargs: Any) -> None:
        calls.append("repair")

    def create_worktree(_head: str, destination: Path) -> Path:
        calls.append("worktree")
        destination.mkdir(parents=True)
        return destination

    def read_repair_checks(_worktree: Path) -> Any:
        calls.append("rerun")
        return red["checks"]

    deps = _wait_deps(
        check_reader=lambda _head: red,
        repair_policy=policy,
        repair_command=["pytest", "-q"],
        repair_command_exec=lambda _argv, _cwd: (0, "passed"),
        repair_worktree_create=lambda _head, destination: (
            destination.mkdir(parents=True) or destination
        ),
        repair_flow=repair_flow,
        repair_check_reader=lambda _worktree: red["checks"],
        repair_attempts_spent=3,
        repair_attempts_cap=2,
    )
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=deps)
    repair_port = make_ci_repair_port(root=repo, home=home, issue=42, deps=deps)
    _drive(repo, home, wait_port=wait_port, stop_at=StoryState.CI_REPAIR)
    result, identity = _resume(repo, home, StoryState.CI_REPAIR, repair_port)
    assert result.state is StoryState.BLOCKED
    assert calls == []
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "attempts_exhausted"
