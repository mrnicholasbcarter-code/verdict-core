"""Operator clear-block resume path tests."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from verdict.actions.registry import run_action
from verdict.closeout.ledger import GENESIS
from verdict.commands.dispatch import dispatch
from verdict.repository_identity import RepositoryIdentity, resolve_repository
from verdict.story_lifecycle.controller import Ports, StoryResult, clear_block
from verdict.story_lifecycle.lease import StoryBusyError, StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState, transition

REPOSITORY = "Acme/Project"
DIGEST = "b" * 64


class FakeIntake:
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
        return {"status": "accepted", "authorized": authorize()}


def _setup(tmp_path: Path) -> tuple[Ports, StageLedger, str]:
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    ports = Ports(
        intake=FakeIntake(),
        home=tmp_path / "home",
        start_run=lambda _run_id: None,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
    )
    story_id = "story-42-" + DIGEST[:12]
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", story_id)
    return ports, ledger, story_id


def _blocked(ledger: StageLedger) -> None:
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        transition(
            StoryState.INTAKE,
            StoryEvent.BLOCK,
            {"reason": "stage_not_installed"},
            ledger=ledger,
            fence=lease.fence,
            lease=lease,
        )


def test_clear_block_resumes_blocked_story_to_intake(tmp_path: Path) -> None:
    ports, ledger, story_id = _setup(tmp_path)
    _blocked(ledger)

    result = clear_block(tmp_path / "repo", 42, reason="operator unblocked", ports=ports)

    assert result == StoryResult(StoryState.INTAKE, story_id)
    entries = ledger.fold()
    last = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert last.fields == {
        "from": "BLOCKED",
        "to": "INTAKE",
        "event": "clear_block",
        "cleared_reason": "operator unblocked",
    }
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "intake_accepted"
        for entry in entries
    )


def test_clear_block_refuses_non_blocked_story(tmp_path: Path) -> None:
    ports, ledger, _ = _setup(tmp_path)

    with pytest.raises(ValueError, match="story_not_blocked"):
        clear_block(tmp_path / "repo", 42, reason="operator unblocked", ports=ports)

    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "clear_block"
        for entry in ledger.fold()
    )


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_clear_block_refuses_missing_reason(tmp_path: Path, reason: Any) -> None:
    ports, ledger, _ = _setup(tmp_path)
    _blocked(ledger)
    before = ledger.path.read_bytes()

    with pytest.raises(ValueError, match="blocked_reason_required"):
        clear_block(tmp_path / "repo", 42, reason=reason, ports=ports)

    assert ledger.path.read_bytes() == before


def test_clear_block_action_refuses_missing_reason() -> None:
    result = run_action("story-clear-block", {"number": 42})

    assert not result.ok
    assert result.exit_code == 3
    assert result.data["status"] == "refused"
    assert result.data["reason"] == "blocked_reason_required"


def test_clear_block_respects_held_lease(tmp_path: Path) -> None:
    ports, ledger, _ = _setup(tmp_path)
    _blocked(ledger)
    holder = StoryLease.acquire(ledger, ttl_seconds=30)
    try:
        before = ledger.path.read_bytes()
        with pytest.raises(StoryBusyError):
            clear_block(tmp_path / "repo", 42, reason="operator unblocked", ports=ports)
        assert ledger.path.read_bytes() == before
    finally:
        holder.release()


def test_clear_block_keeps_hash_chain_intact(tmp_path: Path) -> None:
    ports, ledger, _ = _setup(tmp_path)
    _blocked(ledger)

    clear_block(tmp_path / "repo", 42, reason="operator unblocked", ports=ports)

    entries = ledger.fold()
    previous = GENESIS
    for entry in entries:
        assert entry.prev == previous
        previous = entry.sha256
    assert entries[-1].kind == "lease" and entries[-1].fields["action"] == "release"
    transitions = [entry for entry in entries if entry.kind == "transition"]
    assert transitions[-1].fields["event"] == StoryEvent.CLEAR_BLOCK.value


@pytest.fixture
def accepted_issue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    from test_build_issue_intake import FixtureRunner, fixture

    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("VERDICT_HOME", str(home))
    monkeypatch.chdir(repo)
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
        subprocess.run(["git", *args], check=True)
    answers = [fixture(f"{name}_ok") for name in ("standing", "metadata", "text", "dependency")]
    monkeypatch.setattr("verdict.intake._run_command", FixtureRunner(*(answers * 12)))
    result = run_action("build-issue", {"number": 42})
    assert result.ok, result.data
    return home / "repos" / resolve_repository(repo).key, "story-42-" + result.data[
        "content_digest"
    ][:12]


def test_story_clear_block_cli_resumes_blocked_story(
    accepted_issue: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    state, story = accepted_issue
    assert run_action("story-run", {"number": 42}).data["state"] == "blocked"
    ledger = StageLedger(state / "lifecycle", story)
    assert any(
        entry.kind == "transition" and entry.fields.get("to") == "BLOCKED"
        for entry in ledger.fold()
    )

    from verdict.commands import parsers_story

    parser = argparse.ArgumentParser()
    parsers_story.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        ["story", "clear-block", "42", "--reason", "operator unblocked", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        dispatch(parser, args)

    assert exc.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["state"] == "INTAKE"
    assert data["story_id"] == story
    transitions = [entry for entry in ledger.fold() if entry.kind == "transition"]
    assert transitions[-1].fields["cleared_reason"] == "operator unblocked"


def test_replan_action_requires_boolean() -> None:
    result = run_action("story-clear-block", {"number": 42, "reason": "retry", "replan": "false"})
    assert not result.ok and result.data["reason"] == "invalid_request"


def test_replan_cli_cannot_clear_an_unproven_block(
    accepted_issue: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    from verdict.commands import parsers_story

    state, story = accepted_issue
    assert run_action("story-run", {"number": 42}).data["state"] == "blocked"
    parser = argparse.ArgumentParser()
    parsers_story.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        ["story", "clear-block", "42", "--reason", "retry", "--replan", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        dispatch(parser, args)
    assert exc.value.code != 0
    assert json.loads(capsys.readouterr().out)["reason"] == "replan_not_proven"
    assert not any(
        e.fields.get("event") == "clear_block"
        for e in StageLedger(state / "lifecycle", story).fold()
    )
