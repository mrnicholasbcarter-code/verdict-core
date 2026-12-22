from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.controller import Ports, StoryResult, advance
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryState

REPOSITORY = "Acme/Project"
DIGEST = "b" * 64


class FakeIntake:
    def __init__(self) -> None:
        self.authorizations = 0

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        assert repository == REPOSITORY
        assert issue == 42
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        self.authorizations += 1
        return {"status": "accepted", "authorized": authorize()}


def test_advance_binds_before_start_and_records_research_stage(tmp_path: Path) -> None:
    intake = FakeIntake()
    starts: list[str] = []
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="c" * 40 + "\n", stderr="")

    ports = Ports(
        intake=intake,
        home=tmp_path / "home",
        start_run=starts.append,
        runner=runner,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )
    result = advance(tmp_path / "repo", 42, ports=ports)

    assert result == StoryResult(StoryState.RESEARCH, "story-42-" + "b" * 12)
    assert starts == [result.story_id]
    assert intake.authorizations == 2
    assert calls == []
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", result.story_id)
    entries = ledger.fold()
    kinds = [entry.kind for entry in entries]
    assert kinds.index("story_bound") < kinds.index("intent") < kinds.index("transition")
    transition_entry = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert transition_entry.fields == {
        "from": "INTAKE",
        "to": "RESEARCH",
        "event": "intake_accepted",
        "evidence": {"intake_seq": 7, "content_digest": DIGEST},
    }


def test_controller_does_not_advance_after_run_start_failure(tmp_path: Path) -> None:
    from types import SimpleNamespace

    intake = FakeIntake()
    ports = Ports(
        intake=intake,
        home=tmp_path / "home",
        start_run=lambda _run_id: SimpleNamespace(outcome="BLOCKED", reason="run_refused"),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    result = advance(tmp_path / "repo", 42, ports=ports)

    assert result.state is StoryState.BLOCKED
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", result.story_id)
    assert not any(
        entry.kind == "transition" and entry.fields.get("to") == StoryState.RESEARCH.value
        for entry in ledger.fold()
    )
    repeated = advance(tmp_path / "repo", 42, ports=ports)
    assert repeated == result
    assert (
        sum(
            entry.kind == "transition" and entry.fields.get("to") == StoryState.BLOCKED.value
            for entry in ledger.fold()
        )
        == 1
    )


def test_advance_resumes_without_restarting_bound_run(tmp_path: Path) -> None:
    intake = FakeIntake()
    starts: list[str] = []
    ports = Ports(
        intake=intake,
        home=tmp_path / "home",
        start_run=starts.append,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    first = advance(tmp_path / "repo", 42, ports=ports)
    resumed = advance(tmp_path / "repo", 42, ports=ports)

    assert first == StoryResult(StoryState.RESEARCH, "story-42-" + "b" * 12)
    assert resumed == StoryResult(StoryState.SPECIFY, first.story_id)
    assert starts == [first.story_id]


def test_explicit_uninstalled_specify_port_blocks_with_stage_reason(tmp_path: Path) -> None:
    ports = Ports(
        intake=FakeIntake(),
        home=tmp_path / "home",
        start_run=lambda _run_id: None,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
        specify=NotInstalled("specify"),
    )

    advance(tmp_path / "repo", 42, ports=ports)
    advance(tmp_path / "repo", 42, ports=ports)
    blocked = advance(tmp_path / "repo", 42, ports=ports)

    assert blocked.state is StoryState.BLOCKED
    ledger = StageLedger(
        tmp_path
        / "home"
        / "repos"
        / RepositoryIdentity(tmp_path / "repo", "Acme", "Project").key
        / "lifecycle",
        blocked.story_id,
    )
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "stage_not_installed"
    assert block.fields["stage"] == "specify"


def test_research_base_read_failure_is_blocked_and_persisted(tmp_path: Path) -> None:
    def fail(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("git unavailable")

    ports = Ports(
        intake=FakeIntake(),
        home=tmp_path / "home",
        start_run=lambda _run_id: None,
        runner=fail,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )

    advance(tmp_path / "repo", 42, ports=ports)
    advance(tmp_path / "repo", 42, ports=ports)
    blocked = advance(tmp_path / "repo", 42, ports=ports)
    assert blocked.state is StoryState.BLOCKED

    ledger = StageLedger(
        tmp_path
        / "home"
        / "repos"
        / RepositoryIdentity(tmp_path / "repo", "Acme", "Project").key
        / "lifecycle",
        "story-42-" + "b" * 12,
    )
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "research_basis_unreadable"
